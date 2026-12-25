/** Typed client for the qualix v1 API. */

export const API_BASE =
  (import.meta.env.VITE_QUALIX_API as string | undefined) || "/api/v1";

export class ApiError extends Error {
  status: number;
  constructor(message: string, status: number) {
    super(message);
    this.status = status;
  }
}

export async function api<T>(
  path: string,
  init: RequestInit = {},
): Promise<T> {
  const headers: Record<string, string> = {
    Accept: "application/json",
    ...(init.body ? { "Content-Type": "application/json" } : {}),
    ...(init.headers as Record<string, string> | undefined),
  };
  const res = await fetch(`${API_BASE}${path}`, { ...init, headers });
  const text = await res.text();
  let data: unknown = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    data = text;
  }
  if (!res.ok) {
    const message =
      data && typeof data === "object" && "error" in data
        ? String((data as { error: unknown }).error)
        : `Request failed (${res.status})`;
    throw new ApiError(message, res.status);
  }
  return data as T;
}

function post<T>(path: string, body: unknown): Promise<T> {
  return api<T>(path, { method: "POST", body: JSON.stringify(body) });
}

async function upload<T>(path: string, form: FormData): Promise<T> {
  const res = await fetch(`${API_BASE}${path}`, {
    method: "POST",
    body: form,
    headers: { Accept: "application/json" },
  });
  const text = await res.text();
  let data: unknown = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    data = text;
  }
  if (!res.ok) {
    const message =
      data && typeof data === "object" && "error" in data
        ? String((data as { error: unknown }).error)
        : `Request failed (${res.status})`;
    throw new ApiError(message, res.status);
  }
  return data as T;
}

export interface SurveyColumnPreview {
  ordinal: number;
  name: string;
  inferred_type: string;
  distinct_sample: string[];
  missing_count: number;
}

export interface SurveyPreview {
  sheet: string | null;
  sheets: string[];
  columns: SurveyColumnPreview[];
  row_count: number;
  sample_rows: string[][];
  delimiter: string;
  encoding: string;
  warnings: Array<{ row: number | null; column: number | null; code: string; message: string }>;
}

export interface SurveyImportResult {
  dataset: {
    source_id: string;
    name: string;
    layout: string;
    row_count: number;
    column_count: number;
  };
  columns?: Array<Record<string, unknown>>;
  rows?: Array<Record<string, unknown>>;
  counts?: Record<string, number>;
  warnings?: Array<{ row: number | null; column: number | null; code: string; message: string }>;
  source_ids?: string[];
  dry_run?: boolean;
}

function patch<T>(path: string, body: unknown): Promise<T> {
  return api<T>(path, { method: "PATCH", body: JSON.stringify(body) });
}



export interface FrameworkRow {
  id: string;
  name: string;
  hierarchical_name: string;
  config: Record<string, unknown>;
}

export interface FrameworkAxisItem {
  id: string;
  name: string;
  path: string;
}

export interface FrameworkCellView {
  summary: string;
  summary_format: "plain" | "markdown";
  updated_at: string | null;
  revision: number;
  reference_count: number;
}

export interface FrameworkView {
  id: string;
  name: string;
  hierarchical_name: string;
  rows: FrameworkAxisItem[];
  columns: FrameworkAxisItem[];
  cells: Record<string, FrameworkCellView>;
  privacy_revision: number;
}


export interface MatrixOperand {
  kind: "code" | "attribute_value" | "items";
  id?: string;
  ids?: string[];
  include_children?: boolean;
  attribute_id?: string;
  value?: string;
}

export interface MatrixQueryResponse {
  row_count: number;
  column_count: number;
  cells: number[][];
  count: string;
  matrix_id?: string;
}

export interface CrosstabResponse {
  rows: string[];
  columns: string[];
  cells: number[][];
  count: string;
}

export interface SavedMatrixRow {
  item_id: string;
  matrix_type: string;
  modified_at: string;
  config: Record<string, unknown>;
  name: string;
  hierarchical_name: string;
}

export interface SavedMatrixRerun {
  id: string;
  name: string;
  hierarchical_name: string;
  matrix_type: string;
  config: Record<string, unknown>;
  stored: Record<string, unknown>;
  recomputed: MatrixQueryResponse;
  up_to_date: boolean;
  stale: boolean;
}

export interface MatrixCellReference {
  reference_id: string;
  code_id: string;
  code_name: string;
  code_path: string;
  source_id: string;
  source_path: string;
  start_x: number;
  length_x: number;
  coded_text: string;
  author_name?: string | null;
}

export interface MatrixCellResponse {
  row_index: number;
  column_index: number;
  references: MatrixCellReference[];
  contributing_references: number;
  matrix_id?: string;
  config?: Record<string, unknown>;
}




export interface QdpxLossItem {
  entity: string;
  count: number;
  reason: string;
}

export interface QdpxLossReport {
  format: string;
  generated_at: string;
  items: QdpxLossItem[];
  total_count: number;
  privacy_revision: number;
}

export interface GraphNode {
  id: string;
  label: string;
  path: string;
  type: string;
  degree: number;
  betweenness: number;
  closeness: number;
  references?: number;
}

export interface GraphEdge {
  id?: string;
  source: string;
  target: string;
  name?: string;
  weight?: number;
  type_item_id?: string | null;
}

export interface NetworkGraph {
  nodes: GraphNode[];
  edges: GraphEdge[];
  privacy_revision: number;
}

export interface HierarchyNode {
  id: string;
  name: string;
  references: number;
  sources: number;
  children: HierarchyNode[];
}

export interface HierarchyGraph {
  roots: HierarchyNode[];
  privacy_revision: number;
}

export interface ReportRow {
  item_id: string;
  format: string;
  template: string;
  name: string;
  hierarchical_name: string;
  modified_at: string;
}

export interface ReportDetail extends ReportRow {
  content: string;
  config: string;
}

export interface ReportSummaryResponse {
  data: Record<string, unknown>;
  markdown: string;
  privacy_revision: number;
}


export interface CaseDeletePreview {
  case: { id: string; name: string };
  counts: {
    child_cases: number;
    explicit_source_links: number;
    legacy_source_links: number;
    descendant_sources: number;
    source_consent_links: number;
    attribute_values: number;
    classification_memberships: number;
    dataset_rows: number;
    consent_links: number;
    framework_summaries: number;
  };
  blockers: string[];
  can_delete: boolean;
}


export interface SheetPreviewRow {
  row: number;
  item_id: string | null;
  name: string;
  create: boolean;
  alias: string | null;
  values: Array<{ attribute_id: string; attribute: string; value: string }>;
}

export interface SheetPreview {
  classification: { id: string; name: string; kind: string };
  headers: string[];
  ignored_columns: string[];
  rows: number;
  create_items: number;
  update_items: number;
  planned_values: number;
  new_options: number;
  errors: Array<{ row: number; column: string; error: string }>;
  plan: SheetPreviewRow[];
  can_apply: boolean;
}

export interface SheetImportResult {
  classification_id: string;
  rows: number;
  created_items: number;
  updated_items: number;
  updated_values: number;
  created_options: number;
  new_options: number;
}

export interface CaseValueRow {
  id: string;
  attribute_id: string;
  item_id: string;
  value_text: string | null;
  value_number: number | null;
  value_date: string | null;
  value_bool: number | null;
  option_id: string | null;
  ordinal: number;
  attribute_name: string;
  data_type: string;
  classification_id: string;
}

export interface CaseItemRow {
  id: string;
  type: string;
  subtype?: string | null;
  name: string;
  description: string;
  hierarchical_name: string;
  props: string | Record<string, unknown>;
  parent_id: string | null;
}

export interface CaseRecord {
  item: CaseItemRow;
  values: CaseValueRow[];
}

export interface AttributeDefRow {
  id: string;
  classification_id: string;
  name: string;
  data_type: string;
  ordinal: number;
  description: string;
}

export interface ClassificationRecord {
  item: CaseItemRow;
  attributes: AttributeDefRow[];
  members: Array<{ item_id: string }>;
}

export interface CasesResponse {
  cases: CaseRecord[];
  classifications: ClassificationRecord[];
  attribute_values: Array<{
    attribute_id: string;
    item_id: string;
    value_text: string | null;
  }>;
  privacy_revision: number;
}

export interface CasesFromSourcesResponse {
  created: Array<{ case: CaseItemRow; link?: unknown; reused?: boolean }>;
  skipped: Array<{ source_id: string; case_id?: string }>;
}

export interface CaseSourceLinkRow {
  id?: string;
  case_id?: string;
  source_id: string;
  link_kind: string;
  origin?: string;
  legacy?: boolean;
  ignored?: boolean;
  source: { item_id: string; name: string; format?: string; hierarchical_name?: string };
  start_x?: number | null;
  length_x?: number | null;
  start_y?: number | null;
  length_y?: number | null;
}

export interface CaseSourcesResponse {
  case_id: string;
  links: CaseSourceLinkRow[];
  legacy_links: CaseSourceLinkRow[];
  explicit_count: number;
  legacy_count: number;
  effective_sources: string[];
}

export interface ConsentRow {
  id: string;
  participant_code: string;
  participant_name: string;
  contact: string;
  status: "granted" | "pending" | "declined";
  purposes: string[];
  consent_reference: string;
  granted_at: string | null;
  expires_at: string | null;
  expired: boolean;
  active: boolean;
  notes: string;
  source_ids: string[];
  case_ids: string[];
  cases: Array<{ case_id: string; case_name: string; case_path: string }>;
  created_at: string;
  updated_at: string;
}

export interface SourceConsentState {
  source_id: string;
  name: string;
  state: "consented" | "pending" | "expired" | "declined" | "not_recorded";
  consented: boolean;
  consent_ids: string[];
  active_consent_ids: string[];
  purposes: string[];
  now: string;
}

export interface TombstoneRow {
  id: string;
  consent_id: string;
  participant_code: string;
  source_ids: string[];
  reason: string;
  removed_counts: Record<string, number | string>;
  method: string;
  vacuumed: boolean;
  maintenance_error: string;
  purged_at: string;
  purge_scope: string;
  created_at: string;
}

export interface WithdrawResult {
  tombstone: TombstoneRow;
  tombstone_id: string;
  consent_id: string;
  participant_code: string;
  source_ids: string[];
  full_withdrawal: boolean;
  purge_scope: string;
  counts: Record<string, number | string>;
  residual_pii?: {
    total: number;
    counts: Record<string, number>;
    containers: Record<string, number>;
    item_ids: string[];
  };
  vacuumed: boolean;
  maintenance_error: string;
  secure_delete: boolean;
  backup_note: string;
}

export interface PseudonymRow {
  source_id: string;
  source_name: string;
  pseudonym: string;
  consent_id: string;
  participant_code: string;
  participant_name: string;
  contact: string;
  status: string;
  expires_at: string | null;
  active: boolean;
}

export interface PiiFinding {
  source_id: string;
  source_name: string;
  item_id?: string;
  item_name?: string;
  item_type?: string;
  locator?: string;
  field?: string;
  kind: "email" | "phone" | "url" | "ip" | "name";
  start: number;
  end: number;
  text: string;
  confidence: number;
  origin: string;
}

export interface PiiScanResponse {
  findings: PiiFinding[];
  counts: Record<string, number>;
  total: number;
  returned?: number;
  truncated?: boolean;
  scope?: string;
  sources_scanned: number;
  memos_scanned?: number;
  annotations_scanned?: number;
  items_scanned?: number;
  scanned_by_type?: Record<string, number>;
}

export interface PrivacySettings {
  retention_days: number | null;
  require_consent_for_ai: boolean;
}

export interface RetentionStatus {
  retention_days: number | null;
  as_of: string;
  policy: string;
  due_sources: Array<{ source_id: string; name: string; created_at: string; age_days: number }>;
  due_count: number;
  expired_consents: Array<{ consent_id: string; participant_code: string; status: string; expires_at: string }>;
}

export const CONSENT_PURPOSES = ["analysis", "quotation", "sharing", "ai_processing"] as const;

export interface ProjectInfo {
  title: string;
  description: string;
  modified_at: string;
}

export interface ProjectSummary {
  counts?: Record<string, number>;
}

export interface ProjectResponse {
  project: ProjectInfo;
  summary: ProjectSummary;
  privacy_revision?: number;
}

export interface SourceOriginal {
  available: boolean;
  format: string;
  byte_length?: number | null;
  sha256?: string | null;
  container?: string | null;
  mime_type?: string | null;
  filename?: string | null;
}

export interface SourceRow {
  item_id: string;
  name: string;
  hierarchical_name: string;
  format: string;
  word_count: number;
  char_count: number;
  has_content?: boolean;
  modified_at?: string;
  original?: SourceOriginal;
}

export interface CodeCounts {
  references: number;
  sources: number;
  coded_chars: number;
  chars_total: number;
  coverage: number;
  descendant_codes?: number;
  categories_included?: number;
}

export interface CodebookTreeNode {
  id: string;
  type: "code" | "folder";
  name: string;
  path: string;
  parent_id: string | null;
  ordinal: number;
  depth: number;
  role: string | null;
  aggregate: boolean;
  color_argb: number | null;
  nickname: string;
  description: string;
  system: boolean;
  readonly: boolean;
  created_at?: string;
  modified_at?: string;
  counts: { own: CodeCounts; rollup: CodeCounts };
  children?: CodebookTreeNode[];
  has_children?: boolean;
}

export interface CodebookTree {
  roots: CodebookTreeNode[];
  flat: CodebookTreeNode[];
  total: number;
  codes_total: number;
  folders: number;
  folders_included: boolean;
  sort: string;
  warnings: string[];
  privacy_revision: number;
}

export interface CodeDetailResponse {
  code: CodebookTreeNode & { [key: string]: unknown };
  references: ReferenceRow[];
  total_references: number;
  ai_coder: { id: string; name: string; visible?: boolean };
  coverage: Record<string, unknown>;
  global_coverage: Record<string, unknown>;
  rollup_coverage: Record<string, unknown>;
  rollup_global_coverage: Record<string, unknown>;
  counts: { own: CodeCounts; rollup: CodeCounts } | null;
  properties: {
    id: string; name: string; path: string; description: string;
    nickname: string; role: string; aggregate: boolean;
    color_argb: number | null; system: boolean; readonly: boolean;
    created_at?: string; modified_at?: string;
  };
}

export interface CodeRow {
  code_id: string;
  name: string;
  hierarchical_name: string;
  reference_count: number;
  source_count: number;
  coded_chars: number;
  description?: string;
  nickname?: string;
  code_role?: string;
  aggregate?: boolean;
  color_argb?: number | null;
}

export interface CodingCodePref {
  code_id: string;
  name: string;
  path: string;
  nickname: string;
  color_argb: number | null;
  role: string;
  hierarchical_name: string;
  last_used_at?: string;
  use_count?: number;
}

export interface CodebookImportPreview {
  format: string;
  counts: Record<string, number>;
  rows: Array<{
    line: number | null;
    path: string;
    name: string;
    role: string;
    action: string;
    existing_id: string | null;
    messages: string[];
  }>;
  rows_total: number;
  errors: Array<{ line: number | null; column: string; error: string }>;
  errors_total: number;
  warnings: string[];
  has_blockers: boolean;
  can_apply: boolean;
  on_conflict: string;
  skip_invalid: boolean;
  fingerprint: string;
  privacy_revision: number;
}

export interface SplitRefRow {
  id: string;
  source_id: string;
  source_name?: string | null;
  source_path?: string | null;
  region_id?: string | null;
  ref_type: string;
  start_x: number;
  length_x: number;
  coded_text: string;
  quote_truncated: boolean;
  coder_name: string;
  is_ai: boolean;
  created_at?: string | null;
  anchor_state: string;
}

export interface SplitPreview {
  code: {
    id: string;
    name: string;
    path: string;
    role: string;
    parent_id: string | null;
    description: string;
    ref_counts: { own: number };
  };
  new_codes: Array<{ ref: string; name: string; description: string; color_argb: number | null }>;
  mode: "category" | "independent";
  default: string;
  parent_id: string | null;
  refs: {
    total: number;
    page: number;
    page_size: number;
    items: SplitRefRow[];
    ai_count: number;
    coders: string[];
    by_coder: Record<string, number>;
  };
  dependents: Record<string, number>;
  can_split: boolean;
  blockers: string[];
  warnings: string[];
  fingerprint: string;
  privacy_revision: number;
}

export interface SplitResult {
  code: CodeRow & { id?: string };
  new_codes: Array<{ id: string; name: string }>;
  unassigned_code: { id: string; name: string } | null;
  refs_created: number;
  refs_removed: number;
  refs_kept: number;
  refs_moved: number;
  duplicates_skipped: number;
  warnings: string[];
  command_type: string;
}

export interface CodingPrefs {
  user_id: string | null;
  recent: CodingCodePref[];
  favorites: CodingCodePref[];
  shortcuts: Record<string, CodingCodePref | null>;
  last_code_id: string | null;
  recent_limit: number;
  privacy_revision?: number;
}

export interface ReferenceRow {
  id: string;
  code_id: string;
  code_name: string;
  code_path?: string;
  source_id: string;
  source_name?: string;
  source_path?: string;
  coded_text: string;
  start_x: number;
  length_x: number;
  region_id?: string | null;
  region_start_x?: number;
  region_kind?: string;
  ref_type?: string;
  created_by?: string | null;
  is_ai?: boolean;
  coder_kind?: "ai" | "human" | "unknown";
  coder_id?: string | null;
  coder_name?: string;
  coder_color_hex?: string | null;
  coder_badge?: string | null;
  ai_confirmation_source?: "human" | "autonomy" | "unknown" | null;
  ai_confirmed_by_name?: string;
}

export interface DatasetGridCell {
  ordinal: number;
  state: "value" | "empty" | "null" | "restricted" | "unavailable";
  display_value: string;
  truncated: boolean;
  region_id?: string;
  start_x?: number;
  length_x?: number;
  code_refs?: number;
  case_refs?: number;
  navigation_allowed?: boolean;
}

export interface DatasetGridColumn {
  ordinal: number;
  name: string;
  display_name: string;
  role: string;
  data_type: string;
  question_text: string;
  is_identifier: boolean;
  whole_column_refs: number;
}

export interface DatasetGridRow {
  row_index: number;
  label: string;
  row_mode: string;
  navigation_allowed: boolean;
  source_id: string | null;
  case_id: string | null;
  cells: DatasetGridCell[];
}

export interface DatasetGrid {
  source_id: string;
  layout: string;
  supported: boolean;
  privacy_revision?: number;
  columns: DatasetGridColumn[];
  rows: DatasetGridRow[];
  total_rows: number;
  limit: number;
  offset: number;
  has_more: boolean;
  total_columns: number;
  column_offset: number;
  column_limit: number | null;
  has_more_columns: boolean;
}

export interface CoderRow {
  id: string;
  name: string;
  initials: string;
  color_hex?: string | null;
  badge?: string | null;
  is_ai: boolean;
  visible: boolean;
  reference_count: number;
}

export interface AnnotationRow {
  id: string;
  item_id: string;
  text: string;
  start_x: number;
  length_x: number;
  created_at?: string;
}

export interface SourceDetail {
  source: SourceRow & { plain_text: string; metadata: Record<string, unknown> };
  references: ReferenceRow[];
  total_references?: number;
  annotations: AnnotationRow[];
  regions?: Array<{
    id: string;
    source_id: string;
    ordinal: number;
    kind: string;
    start_x: number;
    length_x: number;
    text: string;
    properties?: Record<string, unknown>;
  }>;
  coverage: { coverage: number; chars_coded: number; chars_total: number };
  privacy_revision?: number;
}

export interface AuditEvent {
  id: string;
  seq: number;
  event_type: string;
  item_id: string | null;
  user_id?: string | null;
  occurred_at: string;
  detail?: unknown;
  command_status?: string | null;
  command_id?: string | null;
  prev_hash?: string;
  hash?: string;
}

export interface AuditResponse {
  events: AuditEvent[];
  stack: { undo: number; redo: number };
  total?: number;
  limit?: number;
  offset?: number;
  order?: string;
  filters?: Record<string, unknown>;
}

export interface AuditQueryFilters {
  type?: string;
  user_id?: string;
  item_id?: string;
  since?: string;
  until?: string;
  search?: string;
  order?: string;
  offset?: number;
}

export interface AuditStats {
  generated_at: string;
  project: { title: string; schema_version: number };
  events: {
    total: number;
    first_seq: number | null;
    first_at: string | null;
    last_seq: number | null;
    last_at: string | null;
  };
  by_type: Array<{ event_type: string; count: number }>;
  by_category: Array<{ category: string; count: number }>;
  by_user: Array<{ user_id: string | null; user_name?: string | null; count: number }>;
  ai: {
    runs: number;
    suggestions: number;
    suggestion_statuses: Record<string, number>;
    confirmed_by_human?: number;
    confirmed_by_autonomy?: number;
    ungrounded: number;
    providers: Array<{ provider: string; model: string; runs: number }>;
    human_confirmed_only: boolean;
  };
  mcp: {
    tool_calls: number;
    tool_calls_ok: number;
    tool_calls_failed: number;
    permission_denied: number;
    auth_denied: number;
    tokens_created: number;
    tokens_revoked: number;
    resource_reads: number;
    prompt_gets: number;
  };
  privacy: {
    consents: number;
    consent_statuses: Record<string, number>;
    source_links: number;
    tombstones: number;
  };
  undo: { undo: number; redo: number };
  verification: { ok: boolean; events: number; errors: unknown[] };
}

export interface SearchHit {
  source_id: string;
  source_path: string;
  start: number;
  end: number;
  text: string;
  context_before: string;
  context_after: string;
}

export interface SearchResponse {
  hits: SearchHit[];
  total: number;
}

export interface MemoRow {
  id?: string;
  item_id?: string;
  name: string;
  hierarchical_name?: string;
  char_count?: number;
  modified_at?: string;
}

export async function downloadProjectExport(
  format: string,
  config?: Record<string, unknown>,
  reportId?: string,
): Promise<string> {
  const body: Record<string, unknown> = { format };
  if (config) body.config = config;
  if (reportId) body.report_id = reportId;
  const res = await fetch(`${API_BASE}/exports`, {
    method: "POST",
    headers: { "Content-Type": "application/json", Accept: "*/*" },
    body: JSON.stringify(body),
  });
  if (!res.ok) {
    let message = `Export failed (${res.status})`;
    try {
      const data = (await res.json()) as { error?: unknown };
      if (data && typeof data.error === "string") message = data.error;
    } catch {
      /* ignore non-JSON errors */
    }
    throw new ApiError(message, res.status);
  }
  const blob = await res.blob();
  let filename = `qualix-export.${format}`;
  const cd = res.headers.get("Content-Disposition") || "";
  const match = cd.match(/filename="([^"]+)"/);
  if (match) filename = match[1];
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
  return filename;
}

export async function fetchQdpxArchive(
  redaction: "none" | "masked" | "consented",
): Promise<{ blob: Blob; filename: string; redaction: string }> {
  const res = await fetch(`${API_BASE}/qdpx/export`, {
    method: "POST",
    headers: { "Content-Type": "application/json", Accept: "application/zip" },
    body: JSON.stringify({ redaction }),
  });
  if (!res.ok) {
    let message = `QDPX export failed (${res.status})`;
    try {
      const data = (await res.json()) as { error?: unknown };
      if (data && typeof data.error === "string") message = data.error;
    } catch {
      /* ignore non-JSON errors */
    }
    throw new ApiError(message, res.status);
  }
  const mediaType = (res.headers.get("Content-Type") || "")
    .split(";")[0].trim().toLowerCase();
  if (mediaType !== "application/zip") {
    throw new ApiError("QDPX export returned an unexpected content type.", res.status);
  }
  const returnedRedaction = (res.headers.get("X-QDPX-Redaction") || "").trim();
  if (returnedRedaction !== redaction) {
    throw new ApiError(
      `QDPX export redaction mismatch (requested ${redaction}, received ${returnedRedaction || "(missing header)"}).`,
      res.status,
    );
  }
  const blob = await res.blob();
  let filename = "project.qdpx";
  const cd = res.headers.get("Content-Disposition") || "";
  const match = cd.match(/filename="([^"]+)"/);
  if (match) filename = match[1];
  return { blob, filename, redaction: returnedRedaction || redaction };
}

export async function fetchClassificationSheet(
  classificationId: string,
  format: "csv" | "tsv" | "xlsx",
  redaction: "none" | "masked" | "consented" = "none",
): Promise<{ blob: Blob; filename: string }> {
  const res = await fetch(
    `${API_BASE}/classifications/${encodeURIComponent(classificationId)}/sheet`
    + `?format=${encodeURIComponent(format)}&redaction=${encodeURIComponent(redaction)}`,
    { headers: { Accept: "*/*" } },
  );
  if (!res.ok) {
    let message = `Sheet export failed (${res.status})`;
    try {
      const data = (await res.json()) as { error?: unknown };
      if (data && typeof data.error === "string") message = data.error;
    } catch {
      /* ignore non-JSON errors */
    }
    throw new ApiError(message, res.status);
  }
  const blob = await res.blob();
  let filename = `sheet.${format}`;
  const cd = res.headers.get("Content-Disposition") || "";
  const match = cd.match(/filename="([^"]+)"/);
  if (match) filename = match[1];
  return { blob, filename };
}

export async function fetchCodebookExport(body: {
  format: "csv" | "json" | "qdc" | "xlsx" | "docx";
  scope_ids?: string[] | null;
  counts?: "both" | "own" | "rollup";
  include_empty?: boolean;
  redaction?: "none" | "masked";
}): Promise<{ blob: Blob; filename: string; warnings: string[] }> {
  const res = await fetch(`${API_BASE}/codebook/export`, {
    method: "POST",
    headers: { "Content-Type": "application/json", Accept: "*/*" },
    body: JSON.stringify(body),
  });
  if (!res.ok) {
    let message = `Codebook export failed (${res.status})`;
    try {
      const data = (await res.json()) as { error?: unknown };
      if (data && typeof data.error === "string") message = data.error;
    } catch {
      /* ignore non-JSON errors */
    }
    throw new ApiError(message, res.status);
  }
  const blob = await res.blob();
  let filename = `codebook.${body.format}`;
  const cd = res.headers.get("Content-Disposition") || "";
  const match = cd.match(/filename="([^"]+)"/);
  if (match) filename = match[1];
  let warnings: string[] = [];
  const raw = res.headers.get("X-Qualix-Codebook-Warnings");
  if (raw) {
    try {
      const parsed = JSON.parse(raw);
      if (Array.isArray(parsed)) warnings = parsed.map(String);
    } catch {
      warnings = [raw];
    }
  }
  return { blob, filename, warnings };
}

export function saveBlobDownload(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export async function downloadQdpx(redaction: "none" | "masked" | "consented"): Promise<string> {
  const { blob, filename } = await fetchQdpxArchive(redaction);
  saveBlobDownload(blob, filename);
  return filename;
}

export async function downloadSharePackage(
  format: "html" | "zip",
  redaction: "none" | "masked" | "consented",
): Promise<string> {
  const res = await fetch(`${API_BASE}/share`, {
    method: "POST",
    headers: { "Content-Type": "application/json", Accept: "*/*" },
    body: JSON.stringify({ format, redaction }),
  });
  if (!res.ok) {
    let message = `Share failed (${res.status})`;
    try {
      const data = (await res.json()) as { error?: unknown };
      if (data && typeof data.error === "string") message = data.error;
    } catch {
      /* ignore non-JSON errors */
    }
    throw new ApiError(message, res.status);
  }
  const blob = await res.blob();
  let filename = `qualix-share.${format}`;
  const cd = res.headers.get("Content-Disposition") || "";
  const match = cd.match(/filename="([^"]+)"/);
  if (match) filename = match[1];
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
  return filename;
}

function auditQueryString(filters?: AuditQueryFilters): string {
  const qs = new URLSearchParams();
  if (!filters) return "";
  for (const key of ["type", "user_id", "item_id", "since", "until", "search", "order"] as const) {
    const value = filters[key];
    if (value && value.trim()) qs.set(key, value.trim());
  }
  if (filters.offset != null && filters.offset > 0) qs.set("offset", String(filters.offset));
  return qs.toString();
}

export async function downloadAuditExport(
  format: string,
  filters?: AuditQueryFilters,
): Promise<string> {
  const qs = new URLSearchParams(auditQueryString(filters));
  qs.set("format", format);
  const res = await fetch(`${API_BASE}/audit/export?${qs.toString()}`, {
    method: "GET",
    headers: { Accept: "*/*" },
  });
  if (!res.ok) {
    let message = `Audit export failed (${res.status})`;
    try {
      const data = (await res.json()) as { error?: unknown };
      if (data && typeof data.error === "string") message = data.error;
    } catch {
      /* ignore non-JSON errors */
    }
    throw new ApiError(message, res.status);
  }
  const blob = await res.blob();
  let filename = `qualix-audit.${format === "markdown" ? "md" : format}`;
  const cd = res.headers.get("Content-Disposition") || "";
  const match = cd.match(/filename="([^"]+)"/);
  if (match) filename = match[1];
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
  return filename;
}

export interface AIRunRow {
  id: string;
  source_id?: string;
  provider?: string;
  model?: string;
  prompt_name?: string;
  status?: string;
  created_at?: string;
}

export interface AISuggestionRow {
  id: string;
  run_id: string;
  source_id: string;
  source_name?: string;
  code_id?: string | null;
  code_name?: string;
  quote?: string;
  rationale?: string;
  confidence?: number | null;
  status: string;
  grounded?: number | boolean;
  start_x?: number;
  length_x?: number;
  decided_by_name?: string;
  decided_at?: string | null;
  decision_note?: string;
}

export interface AISettingsRow {
  enabled: boolean;
  include_code_descriptions?: boolean;
  autonomy_mode: string;
  autonomy_locked: boolean;
  full_auto_expired?: boolean;
  full_auto_expires_at?: string | null;
  pending_consents?: number;
  provider_kinds?: string[];
}

export interface AutonomyPolicy {
  min_confidence: number;
  max_auto_confirms_per_run: number;
  max_auto_confirms_per_source: number;
  allowed_code_ids: string[];
  denied_code_ids: string[];
  require_consent: boolean;
  allowed_code_ids_exhausted?: boolean;
}

export interface AutonomyExceptionRow {
  id: string;
  suggestion_id: string;
  source_id: string;
  run_id?: string | null;
  code_id?: string | null;
  reason: string;
  status: string;
  confidence?: number | null;
  resolution?: string | null;
  resolved_by?: string | null;
  created_at?: string;
}

export interface AutonomyStateRow {
  mode: string;
  locked: boolean;
  locked_by?: string | null;
  locked_reason?: string;
  locked_at?: string | null;
  policy: AutonomyPolicy;
  modes: string[];
  full_auto_expired?: boolean;
  full_auto_active?: boolean;
  full_auto_authorized_by?: string | null;
  full_auto_expires_at?: string | null;
  exceptions: { open: number; total: number };
}

export interface AIStatementDraft {
  text: string;
  updated_at?: string | null;
  updated_by?: string | null;
  revision: string;
}

export interface AIStatementRow {
  generated_at: string;
  runs: number;
  providers: Array<{ provider: string; model: string; runs: number }>;
  suggestions: Record<string, number>;
  ungrounded: number;
  confirmed_by_human: number;
  confirmed_by_autonomy: number;
  active_confirmed_references?: number;
  human_confirmed_only: boolean;
  draft: AIStatementDraft;
  narrative: string;
}

export async function downloadAIStatementExport(format: string): Promise<string> {
  const res = await fetch(
    `${API_BASE}/ai/use-statement/export?format=${encodeURIComponent(format)}`,
    { method: "GET", headers: { Accept: "*/*" } },
  );
  if (!res.ok) {
    let message = `Statement export failed (${res.status})`;
    try {
      const data = (await res.json()) as { error?: unknown };
      if (data && typeof data.error === "string") message = data.error;
    } catch {
      /* ignore non-JSON errors */
    }
    throw new ApiError(message, res.status);
  }
  const blob = await res.blob();
  let filename = `ai-use-statement.${format === "markdown" ? "md" : format}`;
  const cd = res.headers.get("Content-Disposition") || "";
  const match = cd.match(/filename="([^"]+)"/);
  if (match) filename = match[1];
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
  return filename;
}

export interface LogbookEntryRow {
  id: string;
  title: string;
  body: string;
  kind: "note" | "decision" | "reflection" | "method" | "event";
  tags: string[];
  links: string[];
  occurred_at: string;
  created_at: string;
  updated_at: string;
  created_by?: string | null;
  updated_by?: string | null;
  revision: number;
  redacted?: boolean;
}

export async function downloadLogbookExport(
  format: string,
  filters?: { search?: string; tag?: string; link?: string; kind?: string },
): Promise<string> {
  const qs = new URLSearchParams({ format });
  if (filters?.search) qs.set("search", filters.search);
  if (filters?.tag) qs.set("tag", filters.tag);
  if (filters?.link) qs.set("link", filters.link);
  if (filters?.kind) qs.set("kind", filters.kind);
  const res = await fetch(
    `${API_BASE}/logbook/export?${qs.toString()}`,
    { method: "GET", headers: { Accept: "*/*" } },
  );
  if (!res.ok) {
    let message = `Logbook export failed (${res.status})`;
    try {
      const data = (await res.json()) as { error?: unknown };
      if (data && typeof data.error === "string") message = data.error;
    } catch {
      /* ignore non-JSON errors */
    }
    throw new ApiError(message, res.status);
  }
  const blob = await res.blob();
  let filename = `logbook.${format === "markdown" ? "md" : format}`;
  const cd = res.headers.get("Content-Disposition") || "";
  const match = cd.match(/filename="([^"]+)"/);
  if (match) filename = match[1];
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
  return filename;
}

export interface PromptRow {
  id: string;
  key: string;
  name: string;
  task: "general" | "text" | "code" | "code_critic" | "topic" | "agent";
  scope: "global" | "project" | "user";
  owner_id?: string | null;
  body: string;
  version: number;
  versions?: Array<{ version: number; body: string; note?: string; created_at?: string; created_by?: string | null }>;
  builtin: boolean;
  created_at?: string;
  updated_at?: string;
  created_by?: string | null;
  updated_by?: string | null;
  version_count?: number;
}

export interface ChatCitation {
  source_id: string;
  source_name: string;
  start: number;
  length: number;
  text: string;
}

export interface ChatMessageRow {
  id: string;
  role: "user" | "assistant";
  content: string;
  citations: ChatCitation[];
  created_at?: string;
  prompt_id?: string | null;
  prompt_key?: string | null;
  prompt_version?: number | null;
}

export interface AIProviderPreview {
  provider: { kind?: string; base_url?: string; model?: string; local?: boolean };
  credential_source?: string;
  outside_localhost?: boolean;
  requires_consent?: boolean;
  consent_token: string;
  expires_at?: number;
  expires_in_seconds?: number;
  request_preview?: {
    url?: string;
    model?: string;
    temperature?: number;
    max_tokens?: number;
    stream?: boolean;
    messages?: Array<{ role: string; content: string }>;
    sent_fields?: string[];
    codebook_fields?: string[];
    code_description_included?: boolean;
    local_run_params?: Record<string, unknown>;
  };
  data_scope?: {
    codebook_fields?: string[];
    code_description_included?: boolean;
    code_descriptions_sent?: number;
    disclosure?: string;
    source_id?: string;
    source_name?: string;
    source_chars?: number;
    source_preview?: string;
    source_text?: string;
    preview_truncated?: boolean;
    codebook_entries?: number;
    codebook?: Array<Record<string, unknown>>;
    prompt_name?: string;
    prompt_template?: string;
    prompt_template_chars?: number;
    effective_instructions?: string;
    fields_sent?: string[];
    local_run_params?: Record<string, unknown>;
  };
}

export interface ChatProviderPreview {
  provider: Record<string, unknown>;
  credential_source?: string;
  outside_localhost?: boolean;
  requires_consent?: boolean;
  consent_token: string;
  expires_at?: number;
  expires_in_seconds?: number;
  prompt?: { id: string; key: string; name: string; version: number };
  request_preview?: {
    method?: string;
    url?: string;
    model?: string;
    temperature?: number;
    max_tokens?: number;
    stream?: boolean;
    messages?: Array<{ role: string; content: string }>;
    sent_fields?: string[];
  };
  data_scope?: {
    message?: string;
    source_ids?: string[];
    sources?: Array<{
      source_id: string; source_name: string; chars: number;
      sha256: string; preview?: string; preview_truncated?: boolean;
    }>;
    rendered_prompt_chars?: number;
  };
}

export interface ChatSessionRow {
  id: string;
  title: string;
  prompt_id?: string | null;
  user_id?: string | null;
  messages: ChatMessageRow[];
  created_at?: string;
  updated_at?: string;
  message_count?: number;
}

export interface SavedQueryRow {
  item_id: string;
  name: string;
  path: string;
  description: string;
  query_type: "text_search" | "coding" | "qql";
  criteria: Record<string, unknown>;
  created_at?: string;
  modified_at?: string;
  created_by?: string | null;
  modified_by?: string | null;
}

export const apiV1 = {
  version: () =>
    api<{ app: string; version: string; api: string; schema_version: number }>(
      "/version",
    ),
  project: () => api<ProjectResponse>("/project"),
  sources: () => api<{ sources: SourceRow[]; privacy_revision: number }>("/sources"),
  source: (id: string, coder?: string) =>
    api<SourceDetail>(
      `/sources/${encodeURIComponent(id)}${coder ? `?coder=${encodeURIComponent(coder)}` : ""}`,
    ),
  coders: () =>
    api<{ coders: CoderRow[]; ai_coder: CoderRow }>("/coders"),
  createSource: (body: {
    name?: string;
    text?: string;
    path?: string;
    parent_id?: string;
    duplicate_policy?: string;
    consent_id?: string | null;
    expected_privacy_revision?: number;
    draft_started_at?: string;
    scan_pii?: boolean;
  }) => post<{ source: SourceRow; consent_state?: string; pii_scan?: { total: number; counts: Record<string, number>; warns: boolean; findings: Array<Record<string, unknown>>; truncated: boolean } }>("/sources", body),
  sourceContentUrl: (sourceId: string, expectedPrivacyRevision?: number) => {
    const q = expectedPrivacyRevision !== undefined
      ? `?expected_privacy_revision=${encodeURIComponent(String(expectedPrivacyRevision))}`
      : "";
    return `${API_BASE}/sources/${encodeURIComponent(sourceId)}/content${q}`;
  },
  attachSourceOriginal: (sourceId: string, file: File, expectedPrivacyRevision?: number) => {
    const form = new FormData();
    form.append("file", file);
    if (expectedPrivacyRevision !== undefined) {
      form.append("expected_privacy_revision", String(expectedPrivacyRevision));
    }
    return upload<{ source: SourceRow }>(
      `/sources/${encodeURIComponent(sourceId)}/original`, form);
  },
  codes: () =>
    api<{ codes: CodeRow[]; hierarchy: unknown }>("/codes").then((r) => r.codes),
  codesSummary: () =>
    api<{ codes: CodeRow[]; hierarchy: unknown; privacy_revision: number }>("/codes"),
  codebookTree: (params?: {
    include_folders?: boolean;
    coder?: string;
    sort?: "path" | "name" | "references";
    include_empty?: boolean;
  }) => {
    const qs = new URLSearchParams();
    if (params?.include_folders === false) qs.set("include_folders", "false");
    if (params?.coder) qs.set("coder", params.coder);
    if (params?.sort && params.sort !== "path") qs.set("sort", params.sort);
    if (params?.include_empty === false) qs.set("include_empty", "false");
    const q = qs.toString();
    return api<CodebookTree>(`/codebook/tree${q ? `?${q}` : ""}`);
  },
  codeDetail: (id: string, coder?: string) =>
    api<CodeDetailResponse>(
      `/codes/${encodeURIComponent(id)}${coder ? `?coder=${encodeURIComponent(coder)}` : ""}`,
    ),
  moveCode: (id: string, body: {
    parent_id?: string | null;
    before?: string | null;
    after?: string | null;
  }) => post<{ item: CodebookTreeNode }>(
    `/codes/${encodeURIComponent(id)}/move`, body,
  ),
  createItem: (body: {
    type: "folder" | "code";
    name: string;
    parent_id?: string | null;
    description?: string;
    expected_privacy_revision?: number;
    draft_started_at?: string;
  }) =>
    post<{ item: { id: string; name: string } }>("/items", {
      type: body.type,
      name: body.name,
      parent_id: body.parent_id || undefined,
      description: body.description,
      expected_privacy_revision: body.expected_privacy_revision,
      draft_started_at: body.draft_started_at,
    }),
  createCode: (
    name: string,
    parentId?: string | null,
    guard?: { expected_privacy_revision?: number; draft_started_at?: string },
  ) =>
    post<{ item: { id: string; name: string } }>("/items", {
      type: "code",
      name,
      parent_id: parentId || undefined,
      ...(guard || {}),
    }),
  updateCode: (id: string, body: {
    name?: string;
    description?: string;
    nickname?: string;
    role?: "theme" | "category";
    code_role?: "theme" | "category";
    aggregate?: boolean;
    color_argb?: number | null;
    expected_privacy_revision?: number;
    draft_started_at?: string;
  }) => patch<{ code: { id: string; name: string; [key: string]: unknown } }>(
    `/codes/${encodeURIComponent(id)}`, body),
  codebookDeletePreview: (body: {
    code_id: string;
    strategy?: string;
    reassign_to?: string | null;
    child_conflict?: string;
  }) => post<{
    code: { id: string; name: string; hierarchical_name?: string };
    strategy: string;
    child_conflict: string;
    reassign_to: string | null;
    counts: Record<string, number>;
    warnings: string[];
    blockers: string[];
    can_delete: boolean;
    fingerprint: string;
  }>("/codebook/delete/preview", body),
  deleteCode: (id: string, params?: {
    strategy?: string;
    reassign_to?: string;
    child_conflict?: string;
    fingerprint?: string;
    update_autonomy_policy?: boolean;
  }) => {
    const qs = new URLSearchParams();
    if (params?.strategy) qs.set("strategy", params.strategy);
    if (params?.reassign_to) qs.set("reassign_to", params.reassign_to);
    if (params?.child_conflict) qs.set("child_conflict", params.child_conflict);
    if (params?.fingerprint) qs.set("fingerprint", params.fingerprint);
    if (params?.update_autonomy_policy !== undefined) {
      qs.set("update_autonomy_policy", params.update_autonomy_policy ? "true" : "false");
    }
    const q = qs.toString();
    return api<Record<string, unknown>>(
      `/codes/${encodeURIComponent(id)}${q ? `?${q}` : ""}`,
      { method: "DELETE" },
    );
  },
  deleteItem: (id: string) =>
    api<{ deleted: boolean }>(`/items/${encodeURIComponent(id)}`, {
      method: "DELETE",
    }),
  updateItem: (id: string, body: { name?: string; parent_id?: string | null; description?: string; expected_privacy_revision?: number; draft_started_at?: string }) =>
    api<{ item: { id: string; name: string } }>(`/items/${encodeURIComponent(id)}`, {
      method: "PATCH",
      body: JSON.stringify(body),
    }),
  createReference: (body: {
    code_id: string;
    source_id: string;
    start_x: number;
    length_x: number;
    expected_privacy_revision?: number;
    draft_started_at?: string;
    selected_text?: string;
  }) => post<{ reference: ReferenceRow }>("/references", body),
  createInVivoCode: (body: {
    name: string;
    source_id: string;
    start_x: number;
    length_x: number;
    parent_id?: string | null;
    code_ids?: string[];
    created_by?: string;
    selected_text?: string;
    expected_privacy_revision?: number;
    draft_started_at?: string;
  }) =>
    post<{
      code: { id: string; name: string };
      references: Array<{
        code_id: string;
        reference: ReferenceRow;
        created: boolean;
        duplicate: boolean;
      }>;
      created_count: number;
      duplicate_count: number;
    }>("/references/in-vivo", body),
  batchCreateReferences: (body: {
    code_ids: string[];
    source_id: string;
    start_x: number;
    length_x: number;
    allow_duplicate?: boolean;
    expected_privacy_revision?: number;
    draft_started_at?: string;
    selected_text?: string;
    whole_source?: boolean;
  }) =>
    post<{
      references: Array<{
        code_id: string;
        reference: ReferenceRow;
        created: boolean;
        duplicate: boolean;
      }>;
      created_count: number;
      duplicate_count: number;
    }>("/references/batch", body),
  updateReference: (
    id: string,
    body: {
      start_x?: number;
      length_x?: number;
      code_id?: string;
      expected_code_id?: string;
      expected_start_x?: number;
      expected_length_x?: number;
      selected_text?: string;
    },
  ) =>
    api<{ reference: ReferenceRow }>(
      `/references/${encodeURIComponent(id)}`,
      { method: "PATCH", body: JSON.stringify(body) },
    ),
  codebookImportPreview: (body: {
    content: string;
    format?: string;
    filename?: string | null;
    on_conflict?: "reuse" | "rename" | "skip" | "fail";
    skip_invalid?: boolean;
  }) => post<CodebookImportPreview>("/codebook/import/preview", body),
  codebookImport: (body: {
    content: string;
    format?: string;
    filename?: string | null;
    on_conflict?: "reuse" | "rename" | "skip" | "fail";
    skip_invalid?: boolean;
    expected_fingerprint?: string;
    expected_privacy_revision?: number;
    draft_started_at?: string;
  }) => post<{
    created_count: number;
    categories_created: number;
    reused: number;
    renamed: number;
    skipped: number;
    errors: Array<{ line: number | null; column: string; error: string }>;
    warnings: string[];
  }>("/codebook/import", body),
  splitPreview: (body: {
    code_id: string;
    new_codes: Array<{ name: string; ref?: string; description?: string; color_argb?: number | null }>;
    mode: "category" | "independent";
    default?: string;
    parent_id?: string | null;
    page?: number;
    page_size?: number;
  }) => post<SplitPreview>("/codebook/split/preview", body),
  splitCode: (body: {
    code_id: string;
    new_codes: Array<{ name: string; ref?: string; description?: string; color_argb?: number | null }>;
    mode: "category" | "independent";
    default?: string;
    assignments?: Array<{ ref_id: string; to: Array<string | number> }>;
    copy_description?: boolean;
    parent_id?: string | null;
    expected_fingerprint?: string;
    expected_privacy_revision?: number;
    draft_started_at?: string;
  }) => post<SplitResult>("/codebook/split", body),
  codingPrefs: () => api<CodingPrefs>("/coding/prefs"),
  recordRecentCodes: (codeIds: string[]) =>
    post<CodingPrefs>("/coding/recent", { code_ids: codeIds }),
  toggleCodeFavorite: (codeId: string, body: { favorite?: boolean | null; ordinal?: number } = {}) =>
    post<{ favorite: boolean }>(
      `/coding/favorites/${encodeURIComponent(codeId)}`,
      body,
    ),
  setCodeShortcut: (slot: number, codeId: string | null) =>
    api<{ slot: number; code_id: string | null }>(
      `/coding/shortcuts/${slot}`,
      { method: "PUT", body: JSON.stringify({ code_id: codeId }) },
    ),
  deleteReference: (id: string, expectedCodeId?: string,
                    expectedStart?: number, expectedLength?: number) => {
    const qs = new URLSearchParams();
    if (expectedCodeId) qs.set("expected_code_id", expectedCodeId);
    if (expectedStart !== undefined) qs.set("expected_start_x", String(expectedStart));
    if (expectedLength !== undefined) qs.set("expected_length_x", String(expectedLength));
    const suffix = qs.toString() ? `?${qs.toString()}` : "";
    return api<{ deleted: boolean }>(
      `/references/${encodeURIComponent(id)}${suffix}`,
      { method: "DELETE" },
    );
  },
  createAnnotation: (body: {
    item_id: string;
    text: string;
    start_x: number;
    length_x: number;
    region_id?: string | null;
    expected_privacy_revision?: number;
    draft_started_at?: string;
    selected_text?: string;
  }) => post<{ annotation: AnnotationRow }>("/annotations", body),
  deleteAnnotation: (id: string) =>
    api<{ deleted: boolean }>(`/annotations/${encodeURIComponent(id)}`, {
      method: "DELETE",
    }),
  search: (
    q: string,
    mode = "all",
    options?: {
      match_case?: boolean;
      whole_words?: boolean;
      wildcards?: boolean;
      scope?: string;
      max_hits?: number;
      include_children?: boolean;
    },
  ) => {
    const qs = new URLSearchParams({ q, mode });
    qs.set("match_case", options?.match_case ? "1" : "0");
    qs.set("whole_words", options?.whole_words === false ? "0" : "1");
    qs.set("wildcards", options?.wildcards ? "1" : "0");
    if (options?.scope) qs.set("scope", options.scope);
    if (options?.max_hits !== undefined) qs.set("max_hits", String(options.max_hits));
    if (options?.include_children === false) qs.set("include_children", "0");
    return api<SearchResponse>(`/queries/text-search?${qs.toString()}`);
  },
  summary: () =>
    api<{ markdown: string; data: Record<string, unknown> }>("/reports/summary"),
  exportProject: (format: string, config?: Record<string, unknown>, reportId?: string) =>
    downloadProjectExport(format, config, reportId),
  memos: () => api<{ memos: MemoRow[] }>("/memos"),
  createMemo: (name: string, text: string,
               guard?: { expected_privacy_revision?: number;
                         draft_started_at?: string }) =>
    post<{ memo: SourceRow }>("/memos", { name, text, ...(guard || {}) }),
  audit: (limit = 50, filters?: AuditQueryFilters) => {
    const qs = new URLSearchParams();
    qs.set("limit", String(limit));
    const filterQs = auditQueryString(filters);
    if (filterQs) {
      for (const [key, value] of new URLSearchParams(filterQs)) qs.set(key, value);
    }
    return api<AuditResponse>(`/audit?${qs.toString()}`);
  },
  auditStats: () => api<AuditStats>("/audit/stats"),
  auditEventTypes: () => api<{ event_types: Array<{ event_type: string; count: number }> }>("/audit/event-types"),
  downloadAudit: (format: string, filters?: AuditQueryFilters) => downloadAuditExport(format, filters),
  undo: () =>
    api<{ undone: boolean; command_type?: string }>("/undo", { method: "POST" }),
  redo: () =>
    api<{ redone: boolean; command_type?: string }>("/redo", { method: "POST" }),
  runMatrix: (body: {
    rows: MatrixOperand[];
    columns: MatrixOperand[];
    count?: "references" | "sources" | "characters";
    scope_ids?: string[];
    save?: { name: string };
  }) => post<MatrixQueryResponse>("/queries/matrix", body),
  runCrosstab: (body: {
    row_attribute_id: string;
    col_attribute_id: string;
  }) => post<CrosstabResponse>("/queries/crosstab", body),
  matrices: () => api<{ matrices: SavedMatrixRow[] }>("/matrices"),
  matrix: (id: string) =>
    api<SavedMatrixRerun>(`/matrices/${encodeURIComponent(id)}`),
  matrixCell: (id: string, row: number, col: number) =>
    api<MatrixCellResponse>(
      `/matrices/${encodeURIComponent(id)}/cell?row=${row}&col=${col}`),
  frameworks: () => api<{ frameworks: FrameworkRow[] }>("/frameworks"),
  createFramework: (body: {
    name: string;
    row_ids?: string[];
    column_ids?: string[];
    expected_privacy_revision?: number;
    draft_started_at?: string;
  }) => post<{ framework: { item_id: string; id?: string; name?: string } }>(
    "/frameworks", body),
  framework: (id: string) =>
    api<FrameworkView>(`/frameworks/${encodeURIComponent(id)}`),
  addFrameworkItem: (id: string, kind: "row" | "column", itemId: string) =>
    post<FrameworkView>(`/frameworks/${encodeURIComponent(id)}/items`, {
      kind,
      item_id: itemId,
    }),
  setFrameworkCell: (id: string, body: {
    row_item_id: string;
    col_item_id: string;
    summary: string;
    summary_format?: "plain" | "markdown";
    expected_revision: number;
    expected_privacy_revision: number;
    draft_started_at: string;
  }) => post<FrameworkView>(`/frameworks/${encodeURIComponent(id)}/cells`, body),
  graph: (mode: "relationships" | "cooccurrence" | "hierarchy") =>
    api<NetworkGraph | HierarchyGraph>(`/graph?mode=${mode}`),
  qdpxLossReport: (redaction: "none" | "masked" | "consented" = "none") =>
    api<QdpxLossReport>(`/qdpx/loss-report?redaction=${encodeURIComponent(redaction)}`),
  qdpxImport: (form: FormData) =>
    upload<Record<string, unknown>>("/qdpx/import", form),
  classificationSheetPreview: (id: string, form: FormData) =>
    upload<SheetPreview>(
      `/classifications/${encodeURIComponent(id)}/sheet/preview`, form),
  classificationSheetImport: (id: string, form: FormData) =>
    upload<SheetImportResult>(
      `/classifications/${encodeURIComponent(id)}/sheet/import`, form),
  reportSummary: () =>
    api<ReportSummaryResponse>("/reports/summary"),
  reports: () =>
    api<{ reports: ReportRow[]; privacy_revision: number }>("/reports"),
  report: (id: string) =>
    api<{ report: ReportDetail; privacy_revision: number }>(
      `/reports/${encodeURIComponent(id)}`),
  saveReport: (body: {
    name: string;
    format: string;
    config?: Record<string, unknown>;
    expected_privacy_revision?: number;
    draft_started_at?: string;
  }) => post<{ report: ReportDetail }>("/reports", body),
  cases: () => api<CasesResponse>("/cases"),
  createCase: (body: {
    name: string;
    description?: string;
    alias?: string | null;
    parent_id?: string | null;
    expected_privacy_revision?: number;
    draft_started_at?: string;
  }) => post<{ item: CaseItemRow }>("/cases", body),
  updateCase: (id: string, body: {
    name?: string;
    description?: string;
    alias?: string | null;
    parent_id?: string | null;
    expected_privacy_revision?: number;
    draft_started_at?: string;
  }) => patch<{ case: CaseItemRow }>(`/cases/${encodeURIComponent(id)}`, body),
  caseDeletePreview: (id: string) =>
    api<CaseDeletePreview>(`/cases/${encodeURIComponent(id)}/delete-preview`),
  createCasesFromSources: (body: {
    source_ids: string[];
    classification_id?: string | null;
    link_kind?: string;
    existing?: string;
    create_missing_classification?: boolean;
    expected_privacy_revision?: number;
    draft_started_at?: string;
  }) => post<CasesFromSourcesResponse>("/cases/from-sources", body),
  caseSources: (caseId: string) =>
    api<CaseSourcesResponse>(`/cases/${encodeURIComponent(caseId)}/sources`),
  linkCaseSources: (caseId: string, sourceIds: string[], linkKind = "whole") =>
    post<{ created: number; duplicates: number }>(
      `/cases/${encodeURIComponent(caseId)}/sources`,
      { source_ids: sourceIds, link_kind: linkKind },
    ),
  unlinkCaseSource: (caseId: string, sourceId: string, linkId?: string) => {
    const qs = linkId ? `?link_id=${encodeURIComponent(linkId)}` : "";
    return api<{ unlinked: number }>(
      `/cases/${encodeURIComponent(caseId)}/sources/${encodeURIComponent(sourceId)}${qs}`,
      { method: "DELETE" },
    );
  },
  createClassification: (body: {
    name: string;
    kind?: string;
    attributes?: Array<{ name: string; data_type?: string }>;
    expected_privacy_revision?: number;
    draft_started_at?: string;
  }) => post<{ classification: CaseItemRow; attributes: AttributeDefRow[] }>(
    "/classifications", body),
  setAttributeValue: (body: {
    attribute_id: string;
    item_id: string;
    value: unknown;
    ordinal?: number;
    expected_privacy_revision?: number;
    draft_started_at?: string;
  }) => post<{ value: CaseValueRow | null; cleared?: Record<string, unknown> }>(
    "/attribute-values", body),
  privacyConsents: () => api<{ consents: ConsentRow[] }>("/privacy/consents"),
  privacyCreateConsent: (body: Record<string, unknown>) =>
    post<ConsentRow>("/privacy/consents", body),
  privacyUpdateConsent: (id: string, body: Record<string, unknown>) =>
    patch<ConsentRow>(`/privacy/consents/${encodeURIComponent(id)}`, body),
  privacyLinkSources: (id: string, sourceIds: string[]) =>
    post<ConsentRow>(`/privacy/consents/${encodeURIComponent(id)}/sources`, {
      source_ids: sourceIds,
    }),
  privacyUnlinkSource: (id: string, sourceId: string) =>
    api<ConsentRow>(
      `/privacy/consents/${encodeURIComponent(id)}/sources/${encodeURIComponent(sourceId)}`,
      { method: "DELETE" },
    ),
  privacyLinkCases: (id: string, caseIds: string[], allowShared = false) =>
    post<ConsentRow>(`/privacy/consents/${encodeURIComponent(id)}/cases`, {
      case_ids: caseIds,
      allow_shared: allowShared,
    }),
  privacyUnlinkCase: (id: string, caseId: string) =>
    api<ConsentRow>(
      `/privacy/consents/${encodeURIComponent(id)}/cases/${encodeURIComponent(caseId)}`,
      { method: "DELETE" },
    ),
  privacyWithdrawConsent: (id: string, body: Record<string, unknown>) =>
    post<WithdrawResult>(`/privacy/consents/${encodeURIComponent(id)}/withdraw`, body),
  privacySourceStates: () =>
    api<{ sources: SourceConsentState[] }>("/privacy/source-states"),
  privacyTombstones: () => api<{ tombstones: TombstoneRow[] }>("/privacy/tombstones"),
  privacyScanPii: (sourceId?: string, scope: "content" | "all" = "content") =>
    post<PiiScanResponse>("/privacy/pii/scan", {
      ...(sourceId ? { source_id: sourceId } : {}),
      scope,
    }),
  privacyPseudonyms: () => api<{ sources: PseudonymRow[] }>("/privacy/pseudonyms"),
  privacySettings: () =>
    api<{ settings: PrivacySettings; retention: RetentionStatus }>("/privacy/settings"),
  privacyUpdateSettings: (body: Record<string, unknown>) =>
    patch<{ settings: PrivacySettings; retention: RetentionStatus }>("/privacy/settings", body),
  privacyRetryVacuum: () =>
    post<{ pending: number; completed: number; tombstones: TombstoneRow[] }>(
      "/privacy/maintenance/vacuum",
      {},
    ),
  privacyPseudonymUrl: (format: "json" | "csv") =>
    `${API_BASE}/privacy/pseudonyms?format=${format}`,
  aiSettings: () => api<AISettingsRow>("/ai/settings"),
  previewProviderRun: (body: Record<string, unknown>) =>
    post<AIProviderPreview>("/ai/providers/preview", body),
  runProviderRun: (body: Record<string, unknown>) =>
    post<Record<string, unknown>>("/ai/providers/run", body),
  cancelProviderRun: (body: Record<string, unknown>) =>
    post<Record<string, unknown>>("/ai/providers/cancel", body),
  setAiEnabled: (enabled: boolean) =>
    post<AISettingsRow>("/ai/settings", { enabled }),
  setAiCodeDescriptions: (include: boolean) =>
    post<AISettingsRow>("/ai/settings", { include_code_descriptions: include }),
  aiRuns: () => api<{ runs: AIRunRow[] }>("/ai/runs"),
  aiSuggestions: (filters?: { status?: string; source_id?: string; run_id?: string }) => {
    const qs = new URLSearchParams();
    if (filters?.status) qs.set("status", filters.status);
    if (filters?.source_id) qs.set("source_id", filters.source_id);
    if (filters?.run_id) qs.set("run_id", filters.run_id);
    const q = qs.toString();
    return api<{ suggestions: AISuggestionRow[] }>(
      `/ai/suggestions${q ? `?${q}` : ""}`,
    );
  },
  confirmSuggestion: (id: string, body: Record<string, unknown>) =>
    post<Record<string, unknown>>(
      `/ai/suggestions/${encodeURIComponent(id)}/confirm`, body),
  rejectSuggestion: (id: string, body: Record<string, unknown>) =>
    post<Record<string, unknown>>(
      `/ai/suggestions/${encodeURIComponent(id)}/reject`, body),
  disputeSuggestion: (id: string, body: Record<string, unknown>) =>
    post<Record<string, unknown>>(
      `/ai/suggestions/${encodeURIComponent(id)}/dispute`, body),
  autonomy: () => api<AutonomyStateRow>("/ai/autonomy"),
  updateAutonomy: (body: Record<string, unknown>) =>
    patch<AutonomyStateRow>("/ai/autonomy", body),
  evaluateAutonomy: (body: Record<string, unknown>) =>
    post<Record<string, unknown>>("/ai/autonomy/evaluate", body),
  autonomyExceptions: (status = "open") =>
    api<{ exceptions: AutonomyExceptionRow[] }>(
      `/ai/autonomy/exceptions?status=${encodeURIComponent(status)}`,
    ),
  resolveAutonomyException: (id: string, body: Record<string, unknown>) =>
    post<Record<string, unknown>>(
      `/ai/autonomy/exceptions/${encodeURIComponent(id)}/resolve`, body),
  lockAutonomy: (body: Record<string, unknown>) =>
    post<AutonomyStateRow>("/ai/autonomy/lock", body),
  useStatement: () => api<AIStatementRow>("/ai/use-statement"),
  saveStatement: (body: Record<string, unknown>) =>
    post<AIStatementRow>("/ai/use-statement", body),
  downloadStatement: (format: string) => downloadAIStatementExport(format),
  prompts: (params?: { task?: string; scope?: string; user_id?: string }) => {
    const qs = new URLSearchParams();
    if (params?.task) qs.set("task", params.task);
    if (params?.scope) qs.set("scope", params.scope);
    if (params?.user_id) qs.set("user_id", params.user_id);
    const q = qs.toString();
    return api<{ prompts: PromptRow[]; count: number }>(`/prompts${q ? `?${q}` : ""}`);
  },
  prompt: (id: string, user_id?: string) =>
    api<{ prompt: PromptRow }>(`/prompts/${encodeURIComponent(id)}${user_id ? `?user_id=${encodeURIComponent(user_id)}` : ""}`),
  createPrompt: (body: Record<string, unknown>) =>
    post<{ prompt: PromptRow }>("/prompts", body),
  updatePrompt: (id: string, body: Record<string, unknown>) =>
    patch<{ prompt: PromptRow }>(`/prompts/${encodeURIComponent(id)}`, body),
  deletePrompt: (id: string, user_id?: string) =>
    api<{ deleted: boolean }>(`/prompts/${encodeURIComponent(id)}${user_id ? `?user_id=${encodeURIComponent(user_id)}` : ""}`, { method: "DELETE" }),
  renderPrompt: (id: string, variables: Record<string, unknown>) =>
    post<{ prompt: PromptRow; rendered: string; variables: string[]; unresolved_variables: string[] }>(`/prompts/${encodeURIComponent(id)}/render`, { variables }),
  chatSessions: (limit = 100, user_id?: string) =>
    api<{ sessions: ChatSessionRow[]; count: number }>(
      `/chat/sessions?limit=${limit}${user_id ? `&user_id=${encodeURIComponent(user_id)}` : ""}`),
  chatSession: (id: string) =>
    api<{ session: ChatSessionRow }>(`/chat/sessions/${encodeURIComponent(id)}`),
  createChatSession: (body: Record<string, unknown>) =>
    post<{ session: ChatSessionRow }>("/chat/sessions", body),
  deleteChatSession: (id: string) =>
    api<{ deleted: boolean }>(`/chat/sessions/${encodeURIComponent(id)}`, { method: "DELETE" }),
  sendChat: (body: Record<string, unknown>) =>
    post<{ session: ChatSessionRow; message: ChatMessageRow; prompt: PromptRow }>("/chat/send", body),
  previewChatProvider: (body: Record<string, unknown>) =>
    post<ChatProviderPreview>("/chat/provider/preview", body),
  sendChatProvider: (body: Record<string, unknown>) =>
    post<{ session: ChatSessionRow; message: ChatMessageRow; prompt: PromptRow; provider: Record<string, unknown> }>("/chat/provider/send", body),
  saveChatMemo: (sessionId: string, messageId: string, body: Record<string, unknown>) =>
    post<{ memo: SourceRow; session_id: string; message_id: string; stale_citations_omitted?: number }>(
      `/chat/sessions/${encodeURIComponent(sessionId)}/messages/${encodeURIComponent(messageId)}/memo`, body),
  savedQueries: (queryType?: string) =>
    api<{ queries: SavedQueryRow[]; count: number }>(
      `/saved-queries${queryType ? `?type=${encodeURIComponent(queryType)}` : ""}`,
    ),
  createSavedQuery: (body: Record<string, unknown>) =>
    post<{ query: SavedQueryRow }>("/saved-queries", body),
  updateSavedQuery: (id: string, body: Record<string, unknown>) =>
    patch<{ query: SavedQueryRow }>(`/saved-queries/${encodeURIComponent(id)}`, body),
  deleteSavedQuery: (id: string) =>
    api<{ deleted: boolean }>(`/saved-queries/${encodeURIComponent(id)}`, { method: "DELETE" }),
  runSavedQuery: (id: string) =>
    post<{ query: SavedQueryRow; query_type: string; result: Record<string, unknown>; total: number }>(
      `/saved-queries/${encodeURIComponent(id)}/run`, {},
    ),
  surveyInspect: (file: File, sheet?: string, encoding?: string) => {
    const form = new FormData();
    form.append("file", file, file.name);
    if (sheet) form.append("sheet", sheet);
    if (encoding) form.append("encoding", encoding);
    return upload<SurveyPreview>("/imports/survey/inspect", form);
  },
  surveyImport: (
    file: File,
    plan: Record<string, unknown>,
    options?: { dryRun?: boolean; expectedPrivacyRevision?: number | null; parentId?: string },
  ) => {
    const form = new FormData();
    form.append("file", file, file.name);
    form.append("plan", JSON.stringify(plan));
    if (options?.dryRun) form.append("dry_run", "true");
    if (options?.expectedPrivacyRevision !== undefined && options.expectedPrivacyRevision !== null) {
      form.append("expected_privacy_revision", String(options.expectedPrivacyRevision));
    }
    if (options?.parentId) form.append("parent_id", options.parentId);
    return upload<SurveyImportResult>("/imports/survey", form);
  },
  dataset: (sourceId: string, limit = 100, offset = 0) =>
    api<Record<string, unknown>>(
      `/datasets/${encodeURIComponent(sourceId)}?limit=${limit}&offset=${offset}`,
    ),
  datasetGrid: (
    sourceId: string, limit = 50, offset = 0,
    columnOffset = 0, columnLimit: number | null = null,
  ) => {
    const qs = new URLSearchParams({
      limit: String(limit), offset: String(offset),
      column_offset: String(columnOffset),
    });
    if (columnLimit !== null) qs.set("column_limit", String(columnLimit));
    return api<DatasetGrid>(
      `/datasets/${encodeURIComponent(sourceId)}/grid?${qs.toString()}`);
  },
  logbook: (filters?: { search?: string; tag?: string; link?: string; kind?: string; limit?: number; offset?: number }) => {
    const qs = new URLSearchParams();
    if (filters?.search) qs.set("search", filters.search);
    if (filters?.tag) qs.set("tag", filters.tag);
    if (filters?.link) qs.set("link", filters.link);
    if (filters?.kind) qs.set("kind", filters.kind);
    if (filters?.limit !== undefined) qs.set("limit", String(filters.limit));
    if (filters?.offset !== undefined) qs.set("offset", String(filters.offset));
    const q = qs.toString();
    return api<{
      entries: LogbookEntryRow[];
      tags: Array<{ tag: string; count: number }>;
      count: number;
      total: number;
      has_more: boolean;
      privacy_revision: number;
    }>(`/logbook${q ? `?${q}` : ""}`);
  },
  logbookCreate: (body: Record<string, unknown>) =>
    post<{ entry: LogbookEntryRow; privacy_revision: number; tags: Array<{ tag: string; count: number }> }>("/logbook", body),
  logbookUpdate: (id: string, body: Record<string, unknown>) =>
    patch<{ entry: LogbookEntryRow; privacy_revision: number; tags: Array<{ tag: string; count: number }> }>(`/logbook/${encodeURIComponent(id)}`, body),
  logbookDelete: (id: string, expectedRevision?: number) =>
    api<{ deleted: boolean; privacy_revision?: number; tags?: Array<{ tag: string; count: number }> }>(
      `/logbook/${encodeURIComponent(id)}`
        + (expectedRevision !== undefined
          ? `?expected_revision=${encodeURIComponent(String(expectedRevision))}`
          : ""),
      { method: "DELETE" },
    ),
  downloadLogbook: (format: string, filters?: { search?: string; tag?: string; link?: string; kind?: string }) =>
    downloadLogbookExport(format, filters),
  uiPreferences: () =>
    api<{ locale: string; supported_locales: string[] }>("/preferences/ui"),
  updateUiPreferences: (locale: string) =>
    api<{ locale: string; supported_locales: string[]; saved: boolean }>(
      "/preferences/ui",
      { method: "PUT", body: JSON.stringify({ locale }) },
    ),
};

/** TypeScript mirrors of backend/app/schemas/pr_schema.py. Keep in sync. */

export type AgentName = "context_agent" | "breaker_agent" | "verifier_agent" | "patch_agent" | "pipeline";
export type StageKey = Exclude<AgentName, "pipeline">;

export type AgentEventType =
  | "node_started"
  | "node_progress"
  | "node_completed"
  | "node_skipped"
  | "finding_verified"
  | "finding_discarded"
  | "patch_proposed"
  | "awaiting_approval"
  | "pipeline_completed"
  | "error";

export interface AgentEvent {
  run_id: string;
  agent: AgentName;
  type: AgentEventType;
  message: string;
  data: Record<string, unknown>;
  timestamp: string;
}

// --- Context (Phase 1) -------------------------------------------------------

export type Language = "python" | "javascript" | "typescript" | "other";
export type FileStatus = "added" | "modified" | "removed" | "renamed" | "copied" | "changed" | "unchanged";

export interface LineRange {
  start: number;
  end: number;
}

export interface ChangedFile {
  path: string;
  previous_path: string | null;
  status: FileStatus;
  language: Language;
  additions: number;
  deletions: number;
  patch: string;
  raw_url: string | null;
  changed_lines: LineRange[];
  full_content: string | null;
  base_content: string | null;
  content_skipped_reason: string | null;
}

export interface ModifiedSymbol {
  file_path: string;
  name: string;
  qualified_name: string;
  kind: "function" | "method" | "class";
  start_line: number;
  end_line: number;
  changed_lines: LineRange[];
}

export type RelatedReason = "test" | "imported_module" | "caller";

export interface RelatedFile {
  path: string;
  reason: RelatedReason;
  language: Language;
  referenced_symbols: string[];
  content: string;
  truncated: boolean;
}

export interface DiffContext {
  owner: string;
  repo: string;
  number: number;
  title: string;
  body: string | null;
  state: string;
  author: string;
  base_ref: string;
  base_sha: string;
  head_ref: string;
  head_sha: string;
  language: Language;
  files: ChangedFile[];
  modified_symbols: ModifiedSymbol[];
  related_files: RelatedFile[];
}

/** `data` payload of the context_agent `node_completed` event. */
export interface ContextCompletedData {
  title: string;
  author: string;
  language: Language;
  head_sha: string;
  files: string[];
  modified_symbols: string[]; // "path::Qualified.name"
  related_files: { path: string; reason: RelatedReason }[];
}

/** `data` payload of `error` events (e.g. GitHub not found / rate limited). */
export interface ErrorEventData {
  error_type?: string;
  status_code?: number | null;
}

// --- Findings --------------------------------------------------------------

export type TestCategory = "edge_case" | "null_state" | "type_mismatch" | "logic_flaw" | "concurrency";
export type Severity = "low" | "medium" | "high" | "critical";
export type PatchStatus = "pending_approval" | "approved" | "rejected" | "posted";

export interface AdversarialTestCase {
  id: string;
  title: string;
  target_file: string;
  target_symbol: string;
  category: TestCategory;
  severity: Severity;
  hypothesis: string;
  language: string;
  test_filename: string;
  test_code: string;
  setup_commands: string[];
  run_command: string;
}

/** Verifier verdict. Only `assertion` and `crash` can become a BugFinding. */
export type FailureKind = "passed" | "assertion" | "crash" | "harness_error" | "timeout";
/** Outcome of the same test against the PR's base branch. */
export type BaseResult = "passed" | "failed_same" | "failed_different" | "not_applicable" | "error";

export interface VerificationProof {
  test_case_id: string;
  passed: boolean;
  exit_code: number;
  stdout: string;
  stderr: string;
  duration_ms: number;
  sandbox_provider: "e2b" | "docker" | "simulated";
  executed_at: string;
  command: string;
  failure_kind: FailureKind | null;
  exception_type: string | null;
  failure_signature: string | null;
  deterministic: boolean | null;
  reruns: number;
  base_result: BaseResult | null;
}

export interface BugFinding {
  id: string;
  title: string;
  description: string;
  severity: Severity;
  file_path: string;
  line_start: number | null;
  line_end: number | null;
  test_case: AdversarialTestCase;
  proof: VerificationProof;
}

export interface PatchProposal {
  id: string;
  finding_id: string;
  summary: string;
  diff: string;
  status: PatchStatus;
}

export interface ApprovalDecision {
  approved: boolean;
  patch_ids?: string[] | null;
}

export type StageStatus = "pending" | "running" | "awaiting" | "completed" | "skipped" | "failed";

export interface StageState {
  status: StageStatus;
  message: string | null;
}

export const STAGE_ORDER: readonly StageKey[] = [
  "context_agent",
  "breaker_agent",
  "verifier_agent",
  "patch_agent",
] as const;

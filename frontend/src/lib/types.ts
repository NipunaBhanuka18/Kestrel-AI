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

export type TestCategory = "edge_case" | "null_state" | "type_mismatch" | "logic_flaw" | "concurrency";
export type Severity = "low" | "medium" | "high" | "critical";
export type PatchStatus = "pending_approval" | "approved" | "rejected" | "posted";

export interface AdversarialTestCase {
  id: string;
  target_file: string;
  target_symbol: string;
  category: TestCategory;
  hypothesis: string;
  language: string;
  test_code: string;
}

export interface VerificationProof {
  test_case_id: string;
  passed: boolean;
  exit_code: number;
  stdout: string;
  stderr: string;
  duration_ms: number;
  sandbox_provider: "e2b" | "docker" | "simulated";
  executed_at: string;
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

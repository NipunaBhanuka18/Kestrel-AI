/**
 * Offline demo: replays a scripted event sequence that mirrors the backend stub pipeline,
 * so the UI can be previewed without the FastAPI server running.
 */
import type { AgentEvent, AgentEventType, AgentName, BugFinding, PatchProposal } from "./types";

type Emit = (e: AgentEvent) => void;

const sleep = (ms: number, signal?: AbortSignal) =>
  new Promise<void>((resolve, reject) => {
    const t = setTimeout(resolve, ms);
    signal?.addEventListener("abort", () => {
      clearTimeout(t);
      reject(new DOMException("Aborted", "AbortError"));
    });
  });

const FILE = "billing/discounts.py";

const FINDINGS: BugFinding[] = [
  {
    id: "demo-f1",
    title: "apply_discount: null state",
    description: "apply_discount crashes when no discount code is supplied (code=None).",
    severity: "high",
    file_path: FILE,
    line_start: 7,
    line_end: 8,
    test_case: {
      id: "demo-t1",
      title: "apply_discount crashes when no code is supplied",
      target_file: FILE,
      target_symbol: "apply_discount",
      category: "null_state",
      severity: "high",
      hypothesis: "apply_discount crashes when no discount code is supplied (code=None).",
      language: "python",
      test_code:
        "def test_apply_discount_none_code():\n    order = Order(total=Decimal('100'))\n    assert apply_discount(order, None) == Decimal('100')\n",
      test_filename: "test_kestrel_none_code.py",
      setup_commands: [],
      run_command: "python -m pytest -q --tb=native test_kestrel_none_code.py",
    },
    proof: {
      test_case_id: "demo-t1",
      passed: false,
      exit_code: 1,
      stdout: "collected 1 item\n\ndemo-t1.py::test_apply_discount FAILED\n",
      stderr:
        "Traceback (most recent call last):\n  File \"billing/discounts.py\", line 7, in apply_discount\n    rate = DISCOUNTS[code.upper()]\nAttributeError: 'NoneType' object has no attribute 'upper'\n",
      duration_ms: 412,
      sandbox_provider: "e2b",
      executed_at: new Date().toISOString(),
      command: "python -m pytest -q --tb=native test_kestrel_none_code.py",
      failure_kind: "crash",
      exception_type: "AttributeError",
      failure_signature: "AttributeError@billing/discounts.py:7",
      deterministic: true,
      reruns: 1,
      base_result: "passed",
    },
  },
  {
    id: "demo-f2",
    title: "apply_discount: logic flaw",
    description: "A discount rate > 100% produces a negative order total.",
    severity: "critical",
    file_path: FILE,
    line_start: 7,
    line_end: 8,
    test_case: {
      id: "demo-t2",
      title: "VIP rate above 100% yields a negative total",
      target_file: FILE,
      target_symbol: "apply_discount",
      category: "logic_flaw",
      severity: "critical",
      hypothesis: "A discount rate > 100% produces a negative order total.",
      language: "python",
      test_code:
        "def test_apply_discount_never_negative():\n    order = Order(total=Decimal('100'))\n    assert apply_discount(order, 'VIP') >= Decimal('0')\n",
      test_filename: "test_kestrel_negative_total.py",
      setup_commands: [],
      run_command: "python -m pytest -q --tb=native test_kestrel_negative_total.py",
    },
    proof: {
      test_case_id: "demo-t2",
      passed: false,
      exit_code: 1,
      stdout: "collected 1 item\n\ndemo-t2.py::test_apply_discount FAILED\n",
      stderr:
        "AssertionError: assert Decimal('-20.00') >= Decimal('0')\n  where Decimal('-20.00') = apply_discount(Order(total=Decimal('100')), 'VIP')\n",
      duration_ms: 398,
      sandbox_provider: "e2b",
      executed_at: new Date().toISOString(),
      command: "python -m pytest -q --tb=native test_kestrel_negative_total.py",
      failure_kind: "assertion",
      exception_type: "AssertionError",
      failure_signature: "AssertionError@test_kestrel_negative_total.py:4",
      deterministic: true,
      reruns: 1,
      base_result: "passed",
    },
  },
];

const PATCHES: PatchProposal[] = [
  {
    id: "demo-p1",
    finding_id: "demo-f1",
    summary: "Fix apply_discount: null state",
    diff: `--- a/${FILE}\n+++ b/${FILE}\n@@ -6,3 +6,5 @@\n def apply_discount(order, code):\n+    if not code:\n+        return order.total\n     rate = DISCOUNTS[code.upper()]\n     return order.total * (1 - rate)\n`,
    status: "pending_approval",
  },
  {
    id: "demo-p2",
    finding_id: "demo-f2",
    summary: "Fix apply_discount: logic flaw",
    diff: `--- a/${FILE}\n+++ b/${FILE}\n@@ -6,3 +6,3 @@\n def apply_discount(order, code):\n     rate = DISCOUNTS[code.upper()]\n-    return order.total * (1 - rate)\n+    return max(order.total * (1 - min(rate, Decimal("1"))), Decimal("0"))\n`,
    status: "pending_approval",
  },
];

function make(runId: string) {
  return (agent: AgentName, type: AgentEventType, message: string, data: Record<string, unknown> = {}) =>
    ({ run_id: runId, agent, type, message, data, timestamp: new Date().toISOString() }) satisfies AgentEvent;
}

export const DEMO_PR_URL = "https://github.com/acme/checkout/pull/42";

export async function runDemo(runId: string, emit: Emit, signal?: AbortSignal): Promise<void> {
  const ev = make(runId);
  const step = async (e: AgentEvent, ms = 650) => {
    await sleep(ms, signal);
    emit(e);
  };

  await step(ev("context_agent", "node_started", "Fetching acme/checkout#42 via GitHub MCP"), 200);
  await step(ev("context_agent", "node_progress", "Loaded 1 changed file(s) on feat/discount-codes", { files: [FILE] }));
  await step(ev("context_agent", "node_completed", 'Context ready: "feat(billing): support discount codes at checkout" by @octocat'));

  await step(ev("breaker_agent", "node_started", "Analyzing diff for edge cases, null states, type mismatches, and logic flaws"));
  await step(ev("breaker_agent", "node_progress", "[null_state] apply_discount crashes when no discount code is supplied (code=None)."));
  await step(ev("breaker_agent", "node_progress", "[logic_flaw] A discount rate > 100% produces a negative order total."), 450);
  await step(ev("breaker_agent", "node_progress", "[edge_case] Lower-case codes may not match the upper-case discount table."), 450);
  await step(ev("breaker_agent", "node_completed", "Generated 3 adversarial test(s)", { count: 3 }));

  await step(ev("verifier_agent", "node_started", "Executing 3 test(s) against 3f2a9c1 in isolated sandbox"));
  await step(ev("verifier_agent", "finding_verified", `Verified bug: ${FINDINGS[0].title}`, { finding: FINDINGS[0] }), 900);
  await step(ev("verifier_agent", "finding_verified", `Verified bug: ${FINDINGS[1].title}`, { finding: FINDINGS[1] }));
  await step(ev("verifier_agent", "finding_discarded", "Test passed — hypothesis rejected: Lower-case codes may not match the upper-case discount table."));
  await step(ev("verifier_agent", "node_completed", "2 verified bug(s), 1 false positive(s) discarded", { verified: 2, discarded: 1 }));

  await step(ev("patch_agent", "node_started", "Drafting minimal patches for 2 verified bug(s)"));
  for (const patch of PATCHES) {
    await step(ev("patch_agent", "patch_proposed", patch.summary, { patch }), 500);
  }
  await step(ev("patch_agent", "awaiting_approval", "Patches ready — awaiting human approval before posting to GitHub", {
    patch_ids: PATCHES.map((p) => p.id),
  }));
}

export async function resumeDemo(
  runId: string,
  approved: boolean,
  patchIds: string[] | null | undefined,
  emit: Emit,
  signal?: AbortSignal,
): Promise<void> {
  const ev = make(runId);
  const selected = patchIds ?? PATCHES.map((p) => p.id);
  if (approved) {
    for (const id of selected) {
      await sleep(500, signal);
      emit(ev("patch_agent", "node_progress", `Posted patch ${id}`, { patch_id: id, url: `${DEMO_PR_URL}#kestrel-patch-${id}` }));
    }
  }
  await sleep(400, signal);
  emit(ev("patch_agent", "node_completed", approved ? "Patches posted to GitHub" : "Patches rejected by reviewer", { approved }));
  await sleep(300, signal);
  emit(ev("pipeline", "pipeline_completed", "Pipeline complete: 2 verified bug(s)", { verified_bugs: 2, tests_run: 3, approved }));
}

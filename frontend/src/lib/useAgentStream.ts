"use client";

import { useCallback, useEffect, useReducer, useRef } from "react";

import { analyzePR, approveRun } from "./api";
import { resumeDemo, runDemo } from "./demoStream";
import {
  STAGE_ORDER,
  type AgentEvent,
  type BugFinding,
  type PatchProposal,
  type StageKey,
  type StageState,
} from "./types";

export type RunStatus = "idle" | "streaming" | "awaiting_approval" | "completed" | "error";
export type RunMode = "live" | "demo";

export interface AgentStreamState {
  status: RunStatus;
  mode: RunMode;
  runId: string | null;
  prUrl: string | null;
  stages: Record<StageKey, StageState>;
  events: AgentEvent[];
  findings: BugFinding[];
  patches: PatchProposal[];
  discarded: number;
  error: string | null;
  /** `connection`: the backend could not be reached. `pipeline`: a node reported a failure (e.g. PR not found). */
  errorKind: "connection" | "pipeline" | null;
}

type Action =
  | { kind: "start"; mode: RunMode; prUrl: string; runId: string | null }
  | { kind: "event"; event: AgentEvent }
  | { kind: "decide"; approved: boolean; patchIds: string[] | null }
  | { kind: "fail"; error: string }
  | { kind: "ended" }
  | { kind: "reset" };

const initialStages = (): Record<StageKey, StageState> =>
  Object.fromEntries(STAGE_ORDER.map((k) => [k, { status: "pending", message: null }])) as Record<
    StageKey,
    StageState
  >;

const initialState: AgentStreamState = {
  status: "idle",
  mode: "live",
  runId: null,
  prUrl: null,
  stages: initialStages(),
  events: [],
  findings: [],
  patches: [],
  discarded: 0,
  error: null,
  errorKind: null,
};

function setStage(state: AgentStreamState, key: StageKey, patch: Partial<StageState>): AgentStreamState {
  return { ...state, stages: { ...state.stages, [key]: { ...state.stages[key], ...patch } } };
}

function applyEvent(prev: AgentStreamState, e: AgentEvent): AgentStreamState {
  let s: AgentStreamState = { ...prev, runId: prev.runId ?? e.run_id, events: [...prev.events, e] };
  const stage = e.agent === "pipeline" ? null : e.agent;

  switch (e.type) {
    case "node_started":
      if (stage) s = setStage(s, stage, { status: "running", message: e.message });
      break;
    case "node_progress": {
      if (stage) s = setStage(s, stage, { message: e.message });
      const postedId = typeof e.data.patch_id === "string" ? e.data.patch_id : null;
      if (postedId) {
        s.patches = s.patches.map((p) => (p.id === postedId ? { ...p, status: "posted" } : p));
      }
      break;
    }
    case "node_completed":
      if (stage) s = setStage(s, stage, { status: "completed", message: e.message });
      break;
    case "node_skipped":
      if (stage) s = setStage(s, stage, { status: "skipped", message: e.message });
      break;
    case "finding_verified":
      s.findings = [...s.findings, e.data.finding as BugFinding];
      if (stage) s = setStage(s, stage, { message: e.message });
      break;
    case "finding_discarded":
      s.discarded += 1;
      if (stage) s = setStage(s, stage, { message: e.message });
      break;
    case "patch_proposed":
      s.patches = [...s.patches, e.data.patch as PatchProposal];
      if (stage) s = setStage(s, stage, { message: e.message });
      break;
    case "awaiting_approval":
      s.status = "awaiting_approval";
      if (stage) s = setStage(s, stage, { status: "awaiting", message: e.message });
      break;
    case "pipeline_completed":
      s.status = "completed";
      for (const key of STAGE_ORDER) {
        if (s.stages[key].status === "pending") s = setStage(s, key, { status: "skipped" });
      }
      break;
    case "error":
      s = failRun(s, e.message, "pipeline");
      break;
  }
  return s;
}

function failRun(
  prev: AgentStreamState,
  error: string,
  errorKind: NonNullable<AgentStreamState["errorKind"]>,
): AgentStreamState {
  let s: AgentStreamState = { ...prev, status: "error", error, errorKind };
  if (errorKind === "connection") {
    // Approve/reject statuses are optimistic until the server confirms; we can no longer know the outcome.
    s.patches = s.patches.map((p) =>
      p.status === "approved" || p.status === "rejected" ? { ...p, status: "pending_approval" } : p,
    );
  }
  for (const key of STAGE_ORDER) {
    if (s.stages[key].status === "running") s = setStage(s, key, { status: "failed", message: error });
  }
  return s;
}

function reducer(state: AgentStreamState, action: Action): AgentStreamState {
  switch (action.kind) {
    case "start":
      return { ...initialState, stages: initialStages(), status: "streaming", ...action };
    case "event":
      return applyEvent(state, action.event);
    case "decide": {
      const selected = new Set(action.patchIds ?? state.patches.map((p) => p.id));
      return {
        ...setStage(state, "patch_agent", { status: "running", message: "Applying reviewer decision…" }),
        status: "streaming",
        patches: state.patches.map((p) =>
          p.status !== "pending_approval"
            ? p
            : { ...p, status: action.approved && selected.has(p.id) ? "approved" : "rejected" },
        ),
      };
    }
    case "fail":
      return failRun(state, action.error, "connection");
    case "ended":
      // The stream closed without a terminal event (backend restart, proxy timeout, dropped connection).
      return state.status === "streaming"
        ? failRun(state, "The connection closed before the pipeline finished.", "connection")
        : state;
    case "reset":
      return { ...initialState, stages: initialStages() };
  }
}

const isAbort = (err: unknown) => err instanceof DOMException && err.name === "AbortError";

/** Connects to the FastAPI SSE endpoint (or the offline demo) and exposes live pipeline state. */
export function useAgentStream() {
  const [state, dispatch] = useReducer(reducer, initialState);
  const abortRef = useRef<AbortController | null>(null);

  const onEvent = useCallback((event: AgentEvent) => dispatch({ kind: "event", event }), []);

  const newController = () => {
    abortRef.current?.abort();
    const ctrl = new AbortController();
    abortRef.current = ctrl;
    return ctrl;
  };

  const guard = useCallback(async (fn: () => Promise<void>) => {
    try {
      await fn();
      dispatch({ kind: "ended" });
    } catch (err) {
      if (isAbort(err)) return;
      dispatch({ kind: "fail", error: err instanceof Error ? err.message : String(err) });
    }
  }, []);

  const start = useCallback(
    (prUrl: string) => {
      const ctrl = newController();
      dispatch({ kind: "start", mode: "live", prUrl, runId: null });
      void guard(() => analyzePR(prUrl, onEvent, ctrl.signal));
    },
    [guard, onEvent],
  );

  const startDemo = useCallback(
    (prUrl: string) => {
      const ctrl = newController();
      const runId = `demo-${Date.now().toString(36)}`;
      dispatch({ kind: "start", mode: "demo", prUrl, runId });
      void guard(() => runDemo(runId, onEvent, ctrl.signal));
    },
    [guard, onEvent],
  );

  const decide = useCallback(
    (approved: boolean, patchIds: string[] | null = null) => {
      const { runId, mode, status } = state;
      if (!runId || status !== "awaiting_approval") return;
      const ctrl = newController();
      dispatch({ kind: "decide", approved, patchIds });
      void guard(() =>
        mode === "demo"
          ? resumeDemo(runId, approved, patchIds, onEvent, ctrl.signal)
          : approveRun(runId, { approved, patch_ids: patchIds }, onEvent, ctrl.signal),
      );
    },
    [state, guard, onEvent],
  );

  const reset = useCallback(() => {
    abortRef.current?.abort();
    dispatch({ kind: "reset" });
  }, []);

  useEffect(() => () => abortRef.current?.abort(), []);

  return { state, start, startDemo, decide, reset };
}

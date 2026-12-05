"use client";

import { useEffect, useRef } from "react";
import {
  CircleCheck,
  CircleDashed,
  CircleMinus,
  CircleX,
  FlaskConical,
  GitPullRequest,
  Hourglass,
  LoaderCircle,
  Swords,
  Terminal,
  Wrench,
  type LucideIcon,
} from "lucide-react";

import { cn } from "@/lib/utils";
import { STAGE_ORDER, type AgentEvent, type StageKey, type StageState, type StageStatus } from "@/lib/types";

const STAGES: Record<StageKey, { label: string; caption: string; icon: LucideIcon }> = {
  context_agent: { label: "Context Agent", caption: "Diff & repo context", icon: GitPullRequest },
  breaker_agent: { label: "Adversarial Breaker", caption: "Generates failing tests", icon: Swords },
  verifier_agent: { label: "Sandbox Verifier", caption: "Executes in isolation", icon: FlaskConical },
  patch_agent: { label: "Patch Generator", caption: "Minimal fix + approval", icon: Wrench },
};

const STATUS: Record<StageStatus, { label: string; icon: LucideIcon; tone: string; ring: string }> = {
  pending: { label: "Pending", icon: CircleDashed, tone: "text-muted-foreground", ring: "border-border" },
  running: { label: "Running", icon: LoaderCircle, tone: "text-brand", ring: "border-brand/50 shadow-[0_0_24px_-8px_var(--brand)]" },
  awaiting: { label: "Awaiting approval", icon: Hourglass, tone: "text-warning", ring: "border-warning/50" },
  completed: { label: "Completed", icon: CircleCheck, tone: "text-success", ring: "border-success/30" },
  skipped: { label: "Skipped", icon: CircleMinus, tone: "text-muted-foreground", ring: "border-dashed border-border" },
  failed: { label: "Failed", icon: CircleX, tone: "text-destructive", ring: "border-destructive/50" },
};

const AGENT_LABEL: Record<AgentEvent["agent"], string> = {
  context_agent: "context",
  breaker_agent: "breaker",
  verifier_agent: "verifier",
  patch_agent: "patch",
  pipeline: "pipeline",
};

interface AgentPipelineVisualizerProps {
  stages: Record<StageKey, StageState>;
  events: AgentEvent[];
}

export function AgentPipelineVisualizer({ stages, events }: AgentPipelineVisualizerProps) {
  return (
    <section aria-label="Agent pipeline" className="space-y-3">
      <ol className="grid grid-cols-1 gap-2 sm:grid-cols-2 lg:grid-cols-4">
        {STAGE_ORDER.map((key, i) => (
          <StageNode key={key} stageKey={key} state={stages[key]} index={i} />
        ))}
      </ol>
      <ActivityLog events={events} />
    </section>
  );
}

function StageNode({ stageKey, state, index }: { stageKey: StageKey; state: StageState; index: number }) {
  const meta = STAGES[stageKey];
  const status = STATUS[state.status];
  const StageIcon = meta.icon;
  const StatusIcon = status.icon;

  return (
    <li
      className={cn(
        "relative flex min-h-32 flex-col gap-3 rounded-xl border bg-card p-4 transition-all duration-300",
        status.ring,
        state.status === "skipped" && "opacity-60",
      )}
    >
      <div className="flex items-center justify-between">
        <div className="flex items-center gap-2.5">
          <span className="flex size-7 items-center justify-center rounded-md border bg-background">
            <StageIcon className="size-3.5 text-muted-foreground" />
          </span>
          <span className="font-mono text-[11px] text-muted-foreground">0{index + 1}</span>
        </div>
        <span className={cn("inline-flex items-center gap-1.5 text-xs font-medium", status.tone)}>
          <StatusIcon className={cn("size-3.5", state.status === "running" && "animate-spin")} />
          {status.label}
        </span>
      </div>
      <div>
        <div className="text-sm font-medium">{meta.label}</div>
        <div className="text-xs text-muted-foreground">{meta.caption}</div>
      </div>
      <p className="line-clamp-2 min-h-8 text-xs leading-4 text-muted-foreground/90" title={state.message ?? undefined}>
        {state.message ?? "—"}
      </p>
    </li>
  );
}

function ActivityLog({ events }: { events: AgentEvent[] }) {
  const scrollRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const el = scrollRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [events.length]);

  return (
    <div className="overflow-hidden rounded-xl border bg-card">
      <div className="flex items-center gap-2 border-b px-4 py-2 text-xs text-muted-foreground">
        <Terminal className="size-3.5" />
        Live agent reasoning
        <span className="ml-auto font-mono">{events.length} events</span>
      </div>
      <div ref={scrollRef} className="max-h-56 overflow-y-auto px-4 py-3 font-mono text-xs leading-6">
        {events.length === 0 ? (
          <div className="text-muted-foreground/70">Waiting for a pull request…</div>
        ) : (
          events.map((e, i) => (
            <div key={i} className="flex gap-3 animate-in fade-in slide-in-from-bottom-1 duration-300">
              <span className="shrink-0 text-muted-foreground/50">
                {new Date(e.timestamp).toLocaleTimeString([], { hour12: false })}
              </span>
              <span className={cn("w-16 shrink-0", eventTone(e))}>{AGENT_LABEL[e.agent]}</span>
              <span className="min-w-0 break-words text-foreground/85">{e.message}</span>
            </div>
          ))
        )}
      </div>
    </div>
  );
}

function eventTone(e: AgentEvent): string {
  switch (e.type) {
    case "finding_verified":
      return "text-destructive";
    case "finding_discarded":
      return "text-muted-foreground";
    case "awaiting_approval":
      return "text-warning";
    case "node_completed":
    case "pipeline_completed":
      return "text-success";
    case "error":
      return "text-destructive";
    default:
      return "text-brand";
  }
}

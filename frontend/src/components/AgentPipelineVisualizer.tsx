"use client";

import { Fragment, useEffect, useMemo, useRef, useState } from "react";
import {
  CircleCheck,
  CircleDashed,
  CircleMinus,
  CircleX,
  Crosshair,
  FlaskConical,
  GitPullRequest,
  Hourglass,
  ListTree,
  Radio,
  Sparkles,
  Swords,
  Terminal,
  Timer,
  Wrench,
  type LucideIcon,
} from "lucide-react";

import { cn } from "@/lib/utils";
import {
  STAGE_ORDER,
  type AgentEvent,
  type ContextCompletedData,
  type StageKey,
  type StageState,
  type StageStatus,
} from "@/lib/types";

// ---------------------------------------------------------------------------
// Static metadata
// ---------------------------------------------------------------------------

const STAGES: Record<StageKey, { step: number; label: string; caption: string; icon: LucideIcon }> = {
  context_agent: { step: 1, label: "Context & AST", caption: "GitHub ingestion · symbol impact", icon: GitPullRequest },
  breaker_agent: { step: 2, label: "Adversarial Breaker", caption: "Writes tests designed to fail", icon: Swords },
  verifier_agent: { step: 3, label: "Sandbox Verifier", caption: "Executes in isolation", icon: FlaskConical },
  patch_agent: { step: 4, label: "Patch & HITL", caption: "Minimal fix · human approval", icon: Wrench },
};

const TONE: Record<StageStatus, { icon: string; border: string }> = {
  pending: { icon: "text-muted-foreground", border: "border-border" },
  running: { icon: "text-brand", border: "border-brand/60" },
  awaiting: { icon: "text-warning", border: "border-warning/50" },
  completed: { icon: "text-success", border: "border-success/35" },
  skipped: { icon: "text-muted-foreground", border: "border-border" },
  failed: { icon: "text-destructive", border: "border-destructive/50" },
};

const EVENT_LABEL: Record<AgentEvent["type"], { label: string; tone: string }> = {
  node_started: { label: "start", tone: "text-brand" },
  node_progress: { label: "step", tone: "text-info" },
  node_completed: { label: "done", tone: "text-success" },
  node_skipped: { label: "skip", tone: "text-muted-foreground" },
  finding_verified: { label: "bug", tone: "text-destructive" },
  finding_discarded: { label: "noise", tone: "text-muted-foreground" },
  patch_proposed: { label: "patch", tone: "text-indigo" },
  awaiting_approval: { label: "await", tone: "text-warning" },
  pipeline_completed: { label: "end", tone: "text-success" },
  error: { label: "error", tone: "text-destructive" },
};

const AGENT_SHORT: Record<AgentEvent["agent"], string> = {
  context_agent: "context",
  breaker_agent: "breaker",
  verifier_agent: "verifier",
  patch_agent: "patch",
  pipeline: "pipeline",
};

// ---------------------------------------------------------------------------
// Derived per-stage metrics
// ---------------------------------------------------------------------------

interface StageMetrics {
  events: AgentEvent[];
  startedAt: number | null;
  endedAt: number | null;
}

function useStageMetrics(events: AgentEvent[]): Record<StageKey, StageMetrics> {
  return useMemo(() => {
    const out = Object.fromEntries(
      STAGE_ORDER.map((k) => [k, { events: [], startedAt: null, endedAt: null } as StageMetrics]),
    ) as Record<StageKey, StageMetrics>;
    for (const e of events) {
      if (e.agent === "pipeline") continue;
      const m = out[e.agent];
      const t = Date.parse(e.timestamp);
      m.events.push(e);
      if (e.type !== "node_skipped" && m.startedAt === null) m.startedAt = t;
      if (e.type === "node_completed" || e.type === "node_skipped" || e.type === "error") m.endedAt = t;
    }
    return out;
  }, [events]);
}

/** Ticks while something is live so running durations count up; idle otherwise. */
function useNow(active: boolean, intervalMs = 200): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!active) return;
    setNow(Date.now());
    const id = setInterval(() => setNow(Date.now()), intervalMs);
    return () => clearInterval(id);
  }, [active, intervalMs]);
  return now;
}

function formatDuration(ms: number): string {
  if (ms < 0) return "0 ms";
  if (ms < 1000) return `${Math.round(ms)} ms`;
  if (ms < 60_000) return `${(ms / 1000).toFixed(1)} s`;
  const m = Math.floor(ms / 60_000);
  const s = Math.floor((ms % 60_000) / 1000);
  return `${m}m ${s.toString().padStart(2, "0")}s`;
}

const isLive = (s: StageStatus) => s === "running" || s === "awaiting";

// ---------------------------------------------------------------------------
// Component
// ---------------------------------------------------------------------------

interface AgentPipelineVisualizerProps {
  stages: Record<StageKey, StageState>;
  events: AgentEvent[];
  /** Number of findings the verifier discarded as false positives. */
  discarded: number;
}

export function AgentPipelineVisualizer({ stages, events, discarded }: AgentPipelineVisualizerProps) {
  const metrics = useStageMetrics(events);
  const liveStage = STAGE_ORDER.find((k) => isLive(stages[k].status)) ?? null;
  const now = useNow(liveStage !== null);

  // `pinned` = user clicked a node. Otherwise the inspector follows the live node.
  const [pinned, setPinned] = useState<StageKey | null>(null);
  const [tab, setTab] = useState<"node" | "all">("node");
  const lastTouched = [...STAGE_ORDER].reverse().find((k) => stages[k].status !== "pending") ?? null;
  const focused = pinned ?? liveStage ?? lastTouched;

  const select = (key: StageKey) => {
    setPinned((cur) => (cur === key ? null : key));
    setTab("node");
  };

  return (
    <section aria-label="Agent pipeline" className="space-y-3">
      <div
        className="relative overflow-hidden rounded-2xl border bg-card/55 p-3 shadow-[0_1px_2px_oklch(0_0_0/4%)] backdrop-blur-md sm:p-4"
        style={{
          backgroundImage: "radial-gradient(var(--grid-line) 1px, transparent 1px)",
          backgroundSize: "18px 18px",
        }}
      >
        <ol className="flex flex-col lg:grid lg:grid-cols-[minmax(0,1fr)_2.75rem_minmax(0,1fr)_2.75rem_minmax(0,1fr)_2.75rem_minmax(0,1fr)] lg:items-stretch">
          {STAGE_ORDER.map((key, i) => (
            <Fragment key={key}>
              <li className="min-w-0">
                <StageNode
                  stageKey={key}
                  state={stages[key]}
                  metrics={metrics[key]}
                  now={now}
                  selected={focused === key}
                  pinned={pinned === key}
                  discarded={key === "verifier_agent" ? discarded : 0}
                  onSelect={() => select(key)}
                />
              </li>
              {i < STAGE_ORDER.length - 1 && (
                <li aria-hidden className="flex h-10 justify-center lg:h-auto lg:items-center">
                  <Connector from={stages[key].status} to={stages[STAGE_ORDER[i + 1]].status} />
                </li>
              )}
            </Fragment>
          ))}
        </ol>
      </div>

      <Inspector
        focused={focused}
        pinned={pinned}
        liveStage={liveStage}
        onFollowLive={() => setPinned(null)}
        tab={tab}
        onTab={setTab}
        stages={stages}
        metrics={metrics}
        events={events}
        now={now}
      />
    </section>
  );
}

// ---------------------------------------------------------------------------
// Node
// ---------------------------------------------------------------------------

interface StageNodeProps {
  stageKey: StageKey;
  state: StageState;
  metrics: StageMetrics;
  now: number;
  selected: boolean;
  pinned: boolean;
  discarded: number;
  onSelect: () => void;
}

function StageNode({ stageKey, state, metrics, now, selected, pinned, discarded, onSelect }: StageNodeProps) {
  const meta = STAGES[stageKey];
  const { status } = state;
  const running = status === "running";
  const Icon = meta.icon;
  const duration = metrics.startedAt !== null ? (metrics.endedAt ?? now) - metrics.startedAt : null;

  return (
    <button
      type="button"
      disabled={status === "pending"}
      aria-pressed={pinned}
      aria-label={`${meta.label}: ${status}. Inspect events`}
      onClick={onSelect}
      className={cn(
        "group relative flex h-full min-h-[13.5rem] w-full flex-col gap-3 rounded-2xl border bg-card p-4 text-left",
        "transition-[transform,box-shadow,border-color,opacity] duration-300 ease-out",
        "enabled:cursor-pointer enabled:hover:-translate-y-0.5 enabled:hover:shadow-[0_12px_32px_-16px_oklch(0_0_0/30%)]",
        "focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none disabled:cursor-default",
        TONE[status].border,
        status === "pending" && "opacity-65",
        status === "skipped" && "border-dashed opacity-80",
        selected && !running && "ring-2 ring-brand/35 ring-offset-2 ring-offset-background",
      )}
      style={running ? { boxShadow: "0 0 0 1px var(--brand), 0 14px 44px -14px var(--node-glow)" } : undefined}
    >
      {running && (
        <span
          aria-hidden
          className="pointer-events-none absolute -inset-px rounded-2xl border-2 border-brand/70 motion-safe:animate-pulse-ring"
        />
      )}

      <div className="flex items-start justify-between gap-2">
        <span className="relative flex size-10 shrink-0 items-center justify-center rounded-xl border bg-background">
          {running && <span aria-hidden className="absolute inset-0 rounded-xl bg-brand/25 motion-safe:animate-ping" />}
          <Icon className={cn("relative size-[18px] transition-colors", TONE[status].icon)} />
        </span>
        <div className="flex flex-col items-end gap-1">
          <StatusBadge stageKey={stageKey} status={status} />
          {discarded > 0 && (
            <Badge key={`noise-${discarded}`} className="border-border bg-muted text-muted-foreground">
              <Sparkles className="size-2.5" /> Discarded noise ×{discarded}
            </Badge>
          )}
        </div>
      </div>

      <div>
        <div className="font-mono text-[10px] tracking-[0.14em] text-muted-foreground uppercase">Step {meta.step}</div>
        <div className="text-sm font-semibold tracking-tight">{meta.label}</div>
        <div className="text-xs text-muted-foreground">{meta.caption}</div>
      </div>

      {running ? (
        <Telemetry events={metrics.events} />
      ) : (
        <p className="line-clamp-2 min-h-8 text-xs leading-4 text-muted-foreground" title={state.message ?? undefined}>
          {state.message ?? (status === "pending" ? "Waiting for upstream…" : "—")}
        </p>
      )}

      <div className="mt-auto flex items-center justify-between font-mono text-[10px] text-muted-foreground">
        <span className="inline-flex items-center gap-1">
          <Timer className="size-3" />
          {status === "awaiting" ? "waiting for review" : duration !== null ? formatDuration(duration) : "—"}
        </span>
        <span className="inline-flex items-center gap-1 opacity-80 transition-opacity group-enabled:group-hover:opacity-100">
          {metrics.events.length} events
          {status !== "pending" && <Crosshair className="size-3" />}
        </span>
      </div>
    </button>
  );
}

function Badge({ className, children }: { className: string; children: React.ReactNode }) {
  return (
    <span
      className={cn(
        "inline-flex items-center gap-1 rounded-full border px-1.5 py-0.5 font-mono text-[9.5px] font-medium tracking-wide whitespace-nowrap uppercase motion-safe:animate-badge-pop",
        className,
      )}
    >
      {children}
    </span>
  );
}

function StatusBadge({ stageKey, status }: { stageKey: StageKey; status: StageStatus }) {
  // Keyed by status so each transition re-mounts the badge and replays the pop animation.
  switch (status) {
    case "running":
      return (
        <Badge key="running" className="border-brand/40 bg-brand/12 text-brand">
          <span className="relative flex size-1.5">
            <span className="absolute inset-0 rounded-full bg-brand motion-safe:animate-ping" />
            <span className="relative size-1.5 rounded-full bg-brand" />
          </span>
          Active
        </Badge>
      );
    case "awaiting":
      return (
        <Badge key="awaiting" className="border-warning/40 bg-warning/10 text-warning">
          <Hourglass className="size-2.5" /> Awaiting review
        </Badge>
      );
    case "completed":
      return (
        <Badge key="completed" className="border-success/35 bg-success/10 text-success">
          <CircleCheck className="size-2.5" /> Done
        </Badge>
      );
    case "skipped":
      return (
        <Badge key="skipped" className="border-border bg-muted text-muted-foreground">
          <CircleMinus className="size-2.5" /> {stageKey === "patch_agent" ? "Skipped — clean PR" : "Skipped"}
        </Badge>
      );
    case "failed":
      return (
        <Badge key="failed" className="border-destructive/40 bg-destructive/10 text-destructive">
          <CircleX className="size-2.5" /> Failed
        </Badge>
      );
    default:
      return (
        <Badge key="pending" className="border-border bg-transparent text-muted-foreground">
          <CircleDashed className="size-2.5" /> Queued
        </Badge>
      );
  }
}

function Telemetry({ events }: { events: AgentEvent[] }) {
  const offset = Math.max(events.length - 3, 0);
  const tail = events.slice(offset);
  return (
    <div className="rounded-lg border border-brand/25 bg-background/85 px-2.5 py-2 font-mono text-[10.5px] leading-[1.5] motion-safe:animate-in motion-safe:fade-in motion-safe:zoom-in-95">
      <div className="mb-1 flex items-center gap-1 text-[9px] tracking-widest text-brand uppercase">
        <Radio className="size-2.5" /> Live telemetry
      </div>
      {tail.map((e, i) => (
        <div
          key={offset + i}
          className={cn(
            "truncate motion-safe:animate-in motion-safe:fade-in motion-safe:slide-in-from-bottom-1",
            i === tail.length - 1 ? "text-foreground" : "text-muted-foreground",
          )}
          title={e.message}
        >
          <span className="text-brand">›</span> {e.message}
        </div>
      ))}
      <span aria-hidden className="mt-0.5 inline-block h-3 w-1.5 bg-brand motion-safe:animate-caret" />
    </div>
  );
}

// ---------------------------------------------------------------------------
// Connector (energy wire with traveling data packets)
// ---------------------------------------------------------------------------

function Connector({ from, to }: { from: StageStatus; to: StageStatus }) {
  const energized = from === "completed" && to !== "pending";
  const live = energized && isLive(to);
  const dead = to === "skipped" || from === "failed" || to === "failed";

  return (
    <div className="relative flex size-full items-center justify-center">
      {/* Rail: thick, clipped box so packets emerge from one port and vanish into the next. */}
      <div className="relative h-full w-3 overflow-hidden [--px:0] [--py:1] lg:h-3 lg:w-full lg:[--px:1] lg:[--py:0]">
        {/* Base wire */}
        <div
          className={cn(
            "absolute top-0 bottom-0 left-1/2 w-[2px] -translate-x-1/2 lg:top-1/2 lg:right-0 lg:bottom-auto lg:left-0 lg:h-[2px] lg:w-auto lg:translate-x-0 lg:-translate-y-1/2",
            dead ? "border-l-2 border-dashed border-border bg-transparent lg:border-t-2 lg:border-l-0" : "bg-[var(--rail)]",
          )}
        />
        {/* Energized wire */}
        <div
          className={cn(
            "absolute top-0 bottom-0 left-1/2 w-[2px] -translate-x-1/2 transition-opacity duration-500 lg:top-1/2 lg:right-0 lg:bottom-auto lg:left-0 lg:h-[2px] lg:w-auto lg:translate-x-0 lg:-translate-y-1/2",
            "bg-gradient-to-b from-brand to-indigo lg:bg-gradient-to-r",
            energized && !dead ? "opacity-100" : "opacity-0",
          )}
        />
        {/* One-shot transfer burst when the upstream node hands off. */}
        {energized && !dead && <Packet className="motion-safe:animate-packet-burst" size="lg" />}
        {/* Continuous packets while the downstream node is working. */}
        {live &&
          [0, 0.5, 1].map((delay) => (
            <Packet key={delay} className="motion-safe:animate-packet" style={{ animationDelay: `${delay}s` }} />
          ))}
      </div>
      {/* Ports */}
      <span className="absolute top-0 left-1/2 size-1.5 -translate-x-1/2 rounded-full bg-[var(--rail)] lg:top-1/2 lg:left-0 lg:-translate-y-1/2 lg:translate-x-0" />
      <span className="absolute bottom-0 left-1/2 size-1.5 -translate-x-1/2 rounded-full bg-[var(--rail)] lg:top-1/2 lg:right-0 lg:bottom-auto lg:left-auto lg:-translate-y-1/2 lg:translate-x-0" />
    </div>
  );
}

function Packet({
  className,
  style,
  size = "md",
}: {
  className: string;
  style?: React.CSSProperties;
  size?: "md" | "lg";
}) {
  // The lane spans the whole rail; the dot sits at the lane's far end. Animating the lane from -100% to 0
  // along the active axis moves the dot from the upstream port to the downstream port.
  return (
    <span className={cn("absolute inset-0 opacity-0 will-change-transform", className)} style={style}>
      <span
        className={cn(
          "absolute bottom-0 left-1/2 -translate-x-1/2 rounded-full lg:top-1/2 lg:right-0 lg:bottom-auto lg:left-auto lg:translate-x-0 lg:-translate-y-1/2",
          size === "lg" ? "size-3" : "size-2",
        )}
        style={{
          background: "var(--packet-core)",
          boxShadow: "0 0 0 3px var(--packet-glow), 0 0 14px 4px var(--packet-glow)",
        }}
      />
    </span>
  );
}

// ---------------------------------------------------------------------------
// Inspector
// ---------------------------------------------------------------------------

interface InspectorProps {
  focused: StageKey | null;
  pinned: StageKey | null;
  liveStage: StageKey | null;
  onFollowLive: () => void;
  tab: "node" | "all";
  onTab: (t: "node" | "all") => void;
  stages: Record<StageKey, StageState>;
  metrics: Record<StageKey, StageMetrics>;
  events: AgentEvent[];
  now: number;
}

function Inspector({ focused, pinned, liveStage, onFollowLive, tab, onTab, stages, metrics, events, now }: InspectorProps) {
  const scrollRef = useRef<HTMLDivElement>(null);
  const showNode = tab === "node" && focused !== null;
  const rows = showNode && focused ? metrics[focused].events : events;
  const origin = showNode && focused ? metrics[focused].startedAt : events[0] ? Date.parse(events[0].timestamp) : null;
  const following = pinned === null;

  useEffect(() => {
    const el = scrollRef.current;
    if (el && following) el.scrollTop = el.scrollHeight;
  }, [rows.length, following, focused, tab]);

  const m = focused ? metrics[focused] : null;
  const duration = m && m.startedAt !== null ? (m.endedAt ?? now) - m.startedAt : null;

  return (
    <div className="overflow-hidden rounded-2xl border bg-card/80 backdrop-blur-md">
      <div className="flex flex-wrap items-center gap-1 border-b px-2 py-1.5 text-xs">
        <InspectorTab active={showNode} disabled={focused === null} onClick={() => onTab("node")}>
          <Crosshair className="size-3.5" />
          {focused ? STAGES[focused].label : "Node inspector"}
        </InspectorTab>
        <InspectorTab active={!showNode} onClick={() => onTab("all")}>
          <ListTree className="size-3.5" /> All events
          <span className="font-mono text-[10px] text-muted-foreground">{events.length}</span>
        </InspectorTab>
        <div className="ml-auto flex items-center gap-3 pr-2 font-mono text-[10px] text-muted-foreground">
          {showNode && focused && (
            <>
              <span>{stages[focused].status}</span>
              <span className="inline-flex items-center gap-1">
                <Timer className="size-3" />
                {duration !== null ? formatDuration(duration) : "—"}
              </span>
            </>
          )}
          {pinned !== null && liveStage !== null && (
            <button
              type="button"
              onClick={onFollowLive}
              className="inline-flex items-center gap-1 rounded-md border border-brand/40 px-1.5 py-0.5 text-brand transition-colors hover:bg-brand/10"
            >
              <Radio className="size-3" /> Follow live
            </button>
          )}
        </div>
      </div>

      <div ref={scrollRef} className="max-h-64 overflow-y-auto px-4 py-3 font-mono text-xs leading-6">
        {rows.length === 0 ? (
          <div className="flex items-center gap-2 text-muted-foreground/80">
            <Terminal className="size-3.5" />
            {events.length === 0 ? "Waiting for a pull request… click a node once it runs to inspect it." : "No events yet."}
          </div>
        ) : (
          rows.map((e, i) => (
            <div key={i} className="motion-safe:animate-in motion-safe:fade-in">
              <div className="flex gap-3">
                <span className="w-14 shrink-0 text-right text-muted-foreground/60 tabular-nums">
                  {origin !== null ? `+${((Date.parse(e.timestamp) - origin) / 1000).toFixed(2)}s` : ""}
                </span>
                {!showNode && <span className="w-14 shrink-0 text-muted-foreground">{AGENT_SHORT[e.agent]}</span>}
                <span className={cn("w-11 shrink-0", EVENT_LABEL[e.type].tone)}>{EVENT_LABEL[e.type].label}</span>
                <span className="min-w-0 break-words text-foreground/85">{e.message}</span>
              </div>
              {showNode && e.agent === "context_agent" && e.type === "node_completed" && (
                <ContextDetails data={e.data as Partial<ContextCompletedData>} />
              )}
            </div>
          ))
        )}
      </div>
    </div>
  );
}

function InspectorTab({
  active,
  disabled,
  onClick,
  children,
}: {
  active: boolean;
  disabled?: boolean;
  onClick: () => void;
  children: React.ReactNode;
}) {
  return (
    <button
      type="button"
      role="tab"
      aria-selected={active}
      disabled={disabled}
      onClick={onClick}
      className={cn(
        "inline-flex items-center gap-1.5 rounded-lg px-2.5 py-1 transition-colors disabled:opacity-50",
        active ? "bg-accent text-foreground" : "text-muted-foreground enabled:hover:text-foreground",
      )}
    >
      {children}
    </button>
  );
}

/** Rich view of the Phase 1 context payload: modified symbols and related files. */
function ContextDetails({ data }: { data: Partial<ContextCompletedData> }) {
  const symbols = Array.isArray(data.modified_symbols) ? data.modified_symbols : [];
  const related = Array.isArray(data.related_files) ? data.related_files : [];
  if (symbols.length === 0 && related.length === 0) return null;
  return (
    <div className="mt-1 mb-2 ml-[4.25rem] space-y-1.5">
      {symbols.length > 0 && (
        <div className="flex flex-wrap gap-1">
          {symbols.map((s) => {
            const [file, name] = s.split("::");
            return (
              <span key={s} title={file} className="rounded-md border border-brand/30 bg-brand/8 px-1.5 text-[10.5px] leading-5">
                <span className="text-muted-foreground">{file?.split("/").pop()}::</span>
                {name}
              </span>
            );
          })}
        </div>
      )}
      {related.length > 0 && (
        <div className="flex flex-wrap gap-1">
          {related.map((r) => (
            <span key={r.path} className="rounded-md border px-1.5 text-[10.5px] leading-5 text-muted-foreground">
              <span className="text-indigo">{r.reason.replace("_", " ")}</span> {r.path}
            </span>
          ))}
        </div>
      )}
    </div>
  );
}

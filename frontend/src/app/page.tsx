"use client";

import Link from "next/link";
import { ArrowRight, Bug, CircleX, FlaskConical, RotateCcw, ShieldCheck, Swords, Zap } from "lucide-react";

import { AgentPipelineVisualizer } from "@/components/AgentPipelineVisualizer";
import { PRInputBar } from "@/components/PRInputBar";
import { ThemeToggle } from "@/components/ThemeToggle";
import { VerifiedProofCard } from "@/components/VerifiedProofCard";
import { Button } from "@/components/ui/button";
import { DEMO_PR_URL } from "@/lib/demoStream";
import { useAgentStream, type AgentStreamState } from "@/lib/useAgentStream";

export default function Home() {
  const { state, start, startDemo, decide, reset } = useAgentStream();
  const busy = state.status === "streaming";
  const active = state.status !== "idle";
  const pendingPatches = state.patches.filter((p) => p.status === "pending_approval");

  return (
    <div className="relative min-h-dvh overflow-x-hidden">

      <SiteHeader />

      <main className="relative mx-auto w-full max-w-6xl px-5 pb-24">
        <section className="pt-16 pb-10 text-center sm:pt-24">
          <a
            href="#how"
            className="mx-auto mb-6 inline-flex items-center gap-2 rounded-full border bg-card/70 px-3 py-1 text-xs text-muted-foreground backdrop-blur transition-colors hover:text-foreground"
          >
            <span className="size-1.5 rounded-full bg-success" />
            Evidence-driven: every reported bug ships with a failing test.
            <ArrowRight className="size-3" />
          </a>
          <h1 className="text-gradient mx-auto max-w-3xl text-4xl font-semibold tracking-tight sm:text-6xl">
            AI code review that proves every bug.
          </h1>
          <p className="mx-auto mt-5 max-w-2xl text-balance text-base text-muted-foreground sm:text-lg">
            Kestrel attacks your pull request with adversarial tests, runs them in an isolated sandbox, and only
            reports what actually breaks — with a reproduction and a minimal fix.
          </p>
          <div className="mx-auto mt-9 max-w-2xl text-left">
            <PRInputBar onSubmit={start} onDemo={() => startDemo(DEMO_PR_URL)} busy={busy} />
          </div>
        </section>

        <section className="space-y-4" aria-live="polite">
          <RunHeader state={state} onReset={reset} />
          {/* Remount per run so node selection and wire animations start fresh. */}
          <AgentPipelineVisualizer
            key={state.runId ?? "idle"}
            stages={state.stages}
            events={state.events}
            discarded={state.discarded}
          />

          {state.status === "error" && (
            <div className="flex items-start gap-3 rounded-xl border border-destructive/40 bg-destructive/10 p-4 text-sm">
              <CircleX className="mt-0.5 size-4 shrink-0 text-destructive" />
              <div>
                <div className="font-medium text-destructive">
                  {state.errorKind === "connection" ? "Could not reach the Kestrel backend" : "Pipeline stopped"}
                </div>
                <div className="mt-0.5 text-muted-foreground">
                  {state.error}
                  {state.errorKind === "connection" &&
                    state.mode === "live" &&
                    " — is the backend running on NEXT_PUBLIC_API_URL? Try the demo PR to preview offline."}
                </div>
              </div>
            </div>
          )}

          {state.status === "awaiting_approval" && pendingPatches.length > 0 && (
            <div className="flex flex-col gap-3 rounded-xl border border-warning/40 bg-warning/5 p-4 sm:flex-row sm:items-center sm:justify-between">
              <div className="text-sm">
                <div className="font-medium text-warning">Human approval required</div>
                <div className="text-muted-foreground">
                  {pendingPatches.length} patch{pendingPatches.length === 1 ? "" : "es"} ready. Nothing is posted to
                  GitHub until you approve.
                </div>
              </div>
              <div className="flex gap-2">
                <Button variant="outline" size="lg" onClick={() => decide(false)}>
                  Reject all
                </Button>
                <Button size="lg" className="bg-brand text-brand-foreground hover:bg-brand/90" onClick={() => decide(true)}>
                  Approve all
                </Button>
              </div>
            </div>
          )}

          {state.findings.length > 0 && (
            <div className="space-y-3 pt-4">
              <h2 className="flex items-center gap-2 text-sm font-medium">
                <Bug className="size-4 text-destructive" />
                Verified bugs
                <span className="font-mono text-xs text-muted-foreground">
                  {state.findings.length} verified · {state.discarded} discarded as false positives
                </span>
              </h2>
              {state.findings.map((f) => (
                <VerifiedProofCard
                  key={f.id}
                  finding={f}
                  patch={state.patches.find((p) => p.finding_id === f.id)}
                  canApprove={state.status === "awaiting_approval"}
                  onApprove={(patchId) => decide(true, [patchId])}
                />
              ))}
            </div>
          )}

          {state.status === "completed" && state.findings.length === 0 && (
            <div className="flex items-center gap-3 rounded-xl border border-success/30 bg-success/5 p-4 text-sm">
              <ShieldCheck className="size-4 text-success" />
              No verifiable bugs. Every adversarial test passed — nothing to report.
            </div>
          )}
        </section>

        {!active && <HowItWorks />}
      </main>
    </div>
  );
}

function SiteHeader() {
  return (
    <header className="sticky top-0 z-20 border-b border-border/70 bg-background/70 backdrop-blur-md">
      <div className="mx-auto flex h-14 max-w-6xl items-center gap-6 px-5">
        <Link href="/" className="flex items-center gap-2 font-semibold tracking-tight">
          <KestrelMark />
          Kestrel
        </Link>
        <nav className="flex items-center gap-5 text-sm text-muted-foreground">
          <Link href="/" className="text-foreground">Analyzer</Link>
          <span className="cursor-not-allowed opacity-60" title="Coming soon">Audit History</span>
        </nav>
        <div className="ml-auto flex items-center gap-3">
          <span className="hidden rounded-full border bg-card/60 px-2 py-0.5 font-mono text-[11px] text-muted-foreground sm:inline">
            v0.2 · phase 1
          </span>
          <ThemeToggle />
        </div>
      </div>
    </header>
  );
}

function KestrelMark() {
  return (
    <svg viewBox="0 0 24 24" className="size-5 text-brand" fill="none" aria-hidden>
      <path d="M2 14 12 4l10 10-4-2-6 8-6-8-4 2Z" fill="currentColor" fillOpacity=".18" stroke="currentColor" strokeWidth="1.5" strokeLinejoin="round" />
    </svg>
  );
}

function RunHeader({ state, onReset }: { state: AgentStreamState; onReset: () => void }) {
  if (state.status === "idle") {
    return (
      <div className="flex items-center justify-between px-1 text-xs text-muted-foreground">
        <span>Pipeline</span>
        <span className="font-mono">idle</span>
      </div>
    );
  }
  const label: Record<AgentStreamState["status"], string> = {
    idle: "idle",
    streaming: "running",
    awaiting_approval: "awaiting approval",
    completed: "completed",
    error: "failed",
  };
  return (
    <div className="flex items-center justify-between gap-4 px-1 text-xs">
      <div className="min-w-0 truncate text-muted-foreground">
        <span className="mr-2 rounded border px-1.5 py-0.5 font-mono text-[10px] uppercase">{state.mode}</span>
        <span className="font-mono">{state.prUrl}</span>
      </div>
      <div className="flex shrink-0 items-center gap-3">
        <span className="font-mono text-muted-foreground">{label[state.status]}</span>
        <Button variant="ghost" size="sm" onClick={onReset}>
          <RotateCcw /> Reset
        </Button>
      </div>
    </div>
  );
}

const FEATURES = [
  {
    icon: Swords,
    title: "Adversarial by default",
    body: "A breaker agent writes runnable tests targeting null states, type mismatches, and logic flaws in the diff.",
  },
  {
    icon: FlaskConical,
    title: "Proven in a sandbox",
    body: "Every test runs against the PR branch in isolation. If it passes, the finding is discarded. No proof, no comment.",
  },
  {
    icon: Zap,
    title: "Minimal fixes, your call",
    body: "Verified bugs get a minimal patch. Nothing reaches GitHub until a human approves it.",
  },
];

function HowItWorks() {
  return (
    <section id="how" className="mt-20 grid gap-3 sm:grid-cols-3">
      {FEATURES.map(({ icon: Icon, title, body }) => (
        <div key={title} className="rounded-xl border bg-card/60 p-5">
          <Icon className="mb-3 size-4 text-brand" />
          <div className="text-sm font-medium">{title}</div>
          <p className="mt-1.5 text-sm text-muted-foreground">{body}</p>
        </div>
      ))}
    </section>
  );
}

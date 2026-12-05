"use client";

import { useState } from "react";
import {
  Bug,
  Check,
  CircleX,
  FileCode,
  GitBranch,
  LoaderCircle,
  Repeat,
  Send,
  ShieldCheck,
  Terminal,
} from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import type { BaseResult, BugFinding, PatchProposal, Severity } from "@/lib/types";

const BASE_LABEL: Record<BaseResult, { text: string; tone: string }> = {
  passed: { text: "passes on base → introduced by this PR", tone: "text-success" },
  failed_different: { text: "base fails differently → behavior changed by this PR", tone: "text-warning" },
  failed_same: { text: "fails identically on base (pre-existing)", tone: "text-muted-foreground" },
  not_applicable: { text: "base check n/a (new code)", tone: "text-muted-foreground" },
  error: { text: "base check inconclusive", tone: "text-muted-foreground" },
};

const SEVERITY_STYLE: Record<Severity, string> = {
  critical: "bg-destructive/15 text-destructive border-destructive/30",
  high: "bg-brand/15 text-brand border-brand/30",
  medium: "bg-warning/10 text-warning border-warning/25",
  low: "bg-muted text-muted-foreground border-border",
};

type Tab = "test" | "trace" | "patch";

interface VerifiedProofCardProps {
  finding: BugFinding;
  patch?: PatchProposal;
  canApprove: boolean;
  onApprove?: (patchId: string) => void;
}

export function VerifiedProofCard({ finding, patch, canApprove, onApprove }: VerifiedProofCardProps) {
  const [tab, setTab] = useState<Tab>(patch ? "patch" : "trace");
  const { proof, test_case: test } = finding;
  const lines = finding.line_start ? `:${finding.line_start}${finding.line_end ? `-${finding.line_end}` : ""}` : "";

  return (
    <article className="overflow-hidden rounded-xl border bg-card animate-in fade-in slide-in-from-bottom-2 duration-500">
      <header className="flex flex-col gap-3 border-b p-4 sm:flex-row sm:items-start sm:justify-between">
        <div className="min-w-0 space-y-1.5">
          <div className="flex flex-wrap items-center gap-2">
            <Badge variant="outline" className={cn("uppercase tracking-wide", SEVERITY_STYLE[finding.severity])}>
              {finding.severity}
            </Badge>
            <Badge variant="outline" className="gap-1 border-success/30 text-success">
              <ShieldCheck /> Verified in sandbox
            </Badge>
            <span className="font-mono text-xs text-muted-foreground">{test.category}</span>
          </div>
          <h3 className="flex items-center gap-2 text-[15px] font-medium">
            <Bug className="size-4 shrink-0 text-destructive" />
            {finding.title}
          </h3>
          <p className="text-sm text-muted-foreground">{finding.description}</p>
          <p className="inline-flex items-center gap-1.5 font-mono text-xs text-muted-foreground">
            <FileCode className="size-3.5" />
            {finding.file_path}
            {lines}
          </p>
        </div>
        {patch && <PatchAction patch={patch} canApprove={canApprove} onApprove={onApprove} />}
      </header>

      <div role="tablist" className="flex gap-1 border-b px-3 pt-2 text-xs">
        <TabButton active={tab === "test"} onClick={() => setTab("test")}>Reproduction test</TabButton>
        <TabButton active={tab === "trace"} onClick={() => setTab("trace")}>
          Sandbox trace
          <span className="ml-1.5 rounded bg-destructive/15 px-1 font-mono text-[10px] text-destructive">
            exit {proof.exit_code}
          </span>
        </TabButton>
        {patch && <TabButton active={tab === "patch"} onClick={() => setTab("patch")}>Fix patch</TabButton>}
      </div>

      <div className="bg-background/60">
        {tab === "test" && (
          <div>
            <div className="flex flex-wrap gap-x-4 gap-y-1 border-b px-4 py-2 font-mono text-[11px] text-muted-foreground">
              <span className="inline-flex items-center gap-1">
                <FileCode className="size-3" /> {test.test_filename}
              </span>
              <span className="truncate" title={test.run_command}>
                $ {test.run_command}
              </span>
            </div>
            <CodeBlock code={test.test_code} />
          </div>
        )}
        {tab === "trace" && (
          <div>
            <div className="flex flex-wrap gap-x-4 gap-y-1 border-b px-4 py-2 font-mono text-[11px] text-muted-foreground">
              <span className="inline-flex items-center gap-1"><Terminal className="size-3" /> {proof.sandbox_provider}</span>
              <span>{proof.duration_ms} ms</span>
              <span className="text-destructive">
                {proof.failure_kind === "crash" ? "CRASH" : "ASSERTION FAILED"}
                {proof.exception_type ? ` · ${proof.exception_type}` : ""} · exit {proof.exit_code}
              </span>
              {proof.deterministic && (
                <span className="inline-flex items-center gap-1 text-success">
                  <Repeat className="size-3" /> reproduced {proof.reruns + 1}/{proof.reruns + 1} runs
                </span>
              )}
              {proof.base_result && (
                <span className={cn("inline-flex items-center gap-1", BASE_LABEL[proof.base_result].tone)}>
                  <GitBranch className="size-3" /> {BASE_LABEL[proof.base_result].text}
                </span>
              )}
            </div>
            {proof.command && (
              <div className="border-b px-4 py-1.5 font-mono text-[11px] break-all text-muted-foreground">
                $ {proof.command}
              </div>
            )}
            <CodeBlock code={proof.stdout} />
            {proof.stderr && <CodeBlock code={proof.stderr} className="border-t text-destructive/90" />}
          </div>
        )}
        {tab === "patch" && patch && <DiffViewer diff={patch.diff} />}
      </div>
    </article>
  );
}

function PatchAction({
  patch,
  canApprove,
  onApprove,
}: {
  patch: PatchProposal;
  canApprove: boolean;
  onApprove?: (patchId: string) => void;
}) {
  switch (patch.status) {
    case "posted":
      return (
        <span className="inline-flex shrink-0 items-center gap-1.5 text-xs font-medium text-success">
          <Check className="size-3.5" /> Posted to GitHub
        </span>
      );
    case "rejected":
      return (
        <span className="inline-flex shrink-0 items-center gap-1.5 text-xs text-muted-foreground">
          <CircleX className="size-3.5" /> Not posted
        </span>
      );
    case "approved":
      return (
        <span className="inline-flex shrink-0 items-center gap-1.5 text-xs text-muted-foreground">
          <LoaderCircle className="size-3.5 animate-spin" /> Posting…
        </span>
      );
    default:
      return (
        <Button
          size="lg"
          disabled={!canApprove}
          onClick={() => onApprove?.(patch.id)}
          className="shrink-0 bg-brand text-brand-foreground hover:bg-brand/90"
        >
          <Send /> Approve &amp; Post to GitHub
        </Button>
      );
  }
}

function TabButton({ active, onClick, children }: { active: boolean; onClick: () => void; children: React.ReactNode }) {
  return (
    <button
      role="tab"
      aria-selected={active}
      onClick={onClick}
      className={cn(
        "-mb-px inline-flex items-center border-b-2 px-2.5 pb-2 pt-1 transition-colors",
        active ? "border-brand text-foreground" : "border-transparent text-muted-foreground hover:text-foreground",
      )}
    >
      {children}
    </button>
  );
}

function CodeBlock({ code, className }: { code: string; className?: string }) {
  return (
    <pre className={cn("overflow-x-auto px-4 py-3 font-mono text-xs leading-5 text-foreground/85", className)}>
      <code>{code.trimEnd()}</code>
    </pre>
  );
}

function DiffViewer({ diff }: { diff: string }) {
  const lines = diff.trimEnd().split("\n");
  return (
    <pre className="overflow-x-auto py-2 font-mono text-xs leading-5">
      <code>
        {lines.map((line, i) => {
          const tone =
            line.startsWith("+++") || line.startsWith("---")
              ? "text-muted-foreground"
              : line.startsWith("@@")
                ? "text-info bg-info/5"
                : line.startsWith("+")
                  ? "bg-success/10 text-success"
                  : line.startsWith("-")
                    ? "bg-destructive/10 text-destructive"
                    : "text-foreground/80";
          return (
            <div key={i} className={cn("flex px-4", tone)}>
              <span className="mr-4 w-6 shrink-0 select-none text-right text-muted-foreground/40">{i + 1}</span>
              <span className="whitespace-pre">{line || " "}</span>
            </div>
          );
        })}
      </code>
    </pre>
  );
}

"use client";

import { useState, type FormEvent } from "react";
import { GitPullRequest, LoaderCircle, Play, Sparkles } from "lucide-react";

import { Button } from "@/components/ui/button";
import { isValidPrUrl } from "@/lib/api";
import { cn } from "@/lib/utils";

interface PRInputBarProps {
  onSubmit: (prUrl: string) => void;
  onDemo: () => void;
  busy?: boolean;
}

export function PRInputBar({ onSubmit, onDemo, busy = false }: PRInputBarProps) {
  const [url, setUrl] = useState("");
  const [touched, setTouched] = useState(false);
  const valid = isValidPrUrl(url);
  const showError = touched && url.length > 0 && !valid;

  const handleSubmit = (e: FormEvent) => {
    e.preventDefault();
    setTouched(true);
    if (valid && !busy) onSubmit(url.trim());
  };

  return (
    <form onSubmit={handleSubmit} className="w-full" noValidate>
      <div
        className={cn(
          "flex items-center gap-2 rounded-xl border bg-card/80 p-1.5 pl-3.5 shadow-[0_1px_2px_oklch(0_0_0/5%),0_16px_40px_-20px_oklch(0_0_0/28%)] backdrop-blur-md dark:shadow-[0_0_0_1px_oklch(1_0_0/2%),0_8px_30px_-12px_oklch(0_0_0/60%)] transition-colors",
          "focus-within:border-brand/50",
          showError && "border-destructive/60 focus-within:border-destructive/60",
        )}
      >
        <GitPullRequest className="size-4 shrink-0 text-muted-foreground" aria-hidden />
        <input
          type="url"
          inputMode="url"
          spellCheck={false}
          autoComplete="off"
          aria-label="GitHub pull request URL"
          aria-invalid={showError}
          placeholder="https://github.com/owner/repo/pull/123"
          value={url}
          onChange={(e) => setUrl(e.target.value)}
          onBlur={() => setTouched(true)}
          disabled={busy}
          className="h-9 min-w-0 flex-1 bg-transparent font-mono text-sm outline-none placeholder:text-muted-foreground/60 disabled:opacity-60"
        />
        <Button
          type="submit"
          size="lg"
          disabled={busy || !valid}
          className="h-9 bg-brand px-3.5 text-brand-foreground hover:bg-brand/90"
        >
          {busy ? <LoaderCircle className="animate-spin" /> : <Play />}
          Run Verification
        </Button>
      </div>
      <div className="mt-2 flex min-h-5 items-center justify-between gap-4 px-1 text-xs">
        <span className={cn("text-muted-foreground", showError && "text-destructive")}>
          {showError
            ? "Enter a GitHub PR URL like https://github.com/owner/repo/pull/123"
            : "Kestrel only reports bugs it can reproduce in a sandbox."}
        </span>
        <button
          type="button"
          onClick={onDemo}
          disabled={busy}
          className="inline-flex shrink-0 items-center gap-1.5 text-muted-foreground transition-colors hover:text-foreground disabled:opacity-50"
        >
          <Sparkles className="size-3.5 text-brand" />
          Try a demo PR
        </button>
      </div>
    </form>
  );
}

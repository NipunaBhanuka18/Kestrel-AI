import type { AgentEvent, ApprovalDecision } from "./types";

export const API_URL = (process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000").replace(/\/$/, "");

/**
 * Mirrors `_PR_URL_RE` in backend/app/schemas/pr_schema.py: http(s), optional www., trailing sub-pages
 * (/files, /commits/<sha>), query strings and fragments. The backend normalizes to the canonical URL.
 */
export const PR_URL_PATTERN =
  /^https?:\/\/(?:www\.)?github\.com\/[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}\/[A-Za-z0-9._-]{1,100}\/pull\/[1-9]\d{0,9}(?:\/[A-Za-z0-9._/-]*)?(?:[?#].*)?$/;

export function isValidPrUrl(url: string): boolean {
  return PR_URL_PATTERN.test(url.trim());
}

/**
 * POST a JSON body and consume the Server-Sent Events response.
 * (Native EventSource only supports GET, so we parse the stream from fetch.)
 */
export async function postSSE(
  path: string,
  body: unknown,
  onEvent: (event: AgentEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  const res = await fetch(`${API_URL}${path}`, {
    method: "POST",
    headers: { "Content-Type": "application/json", Accept: "text/event-stream" },
    body: JSON.stringify(body),
    signal,
  });
  if (!res.ok || !res.body) {
    const text = await res.text().catch(() => "");
    let detail = text;
    try {
      const parsed: unknown = JSON.parse(text);
      if (parsed && typeof parsed === "object" && "detail" in parsed && typeof parsed.detail === "string") {
        detail = parsed.detail; // FastAPI HTTPException body: {"detail": "..."}
      }
    } catch {
      // not JSON: keep the raw text
    }
    throw new Error(`Request failed (${res.status}): ${detail || res.statusText}`);
  }

  const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += value;
    const blocks = buffer.split(/\r?\n\r?\n/);
    buffer = blocks.pop() ?? "";
    for (const block of blocks) {
      const data = block
        .split(/\r?\n/)
        .filter((line) => line.startsWith("data:"))
        .map((line) => line.slice(5).trimStart())
        .join("\n");
      if (data) onEvent(JSON.parse(data) as AgentEvent);
    }
  }
}

export function analyzePR(prUrl: string, onEvent: (e: AgentEvent) => void, signal?: AbortSignal) {
  return postSSE("/api/v1/analyze", { pr_url: prUrl.trim() }, onEvent, signal);
}

export function approveRun(
  runId: string,
  decision: ApprovalDecision,
  onEvent: (e: AgentEvent) => void,
  signal?: AbortSignal,
) {
  return postSSE(`/api/v1/runs/${encodeURIComponent(runId)}/approve`, decision, onEvent, signal);
}

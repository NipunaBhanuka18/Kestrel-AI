# Kestrel — Frontend

Next.js 15 (App Router) + TypeScript + Tailwind CSS v4 + shadcn/ui.

```bash
cp .env.example .env.local   # NEXT_PUBLIC_API_URL=http://localhost:8000
npm install
npm run dev                  # http://localhost:3000
```

- `src/lib/useAgentStream.ts`: reducer-based hook that consumes the backend SSE stream (or the offline demo).
- `src/lib/api.ts`: `fetch`-based SSE client. Native `EventSource` can't send POST bodies, so the stream is parsed manually.
- `src/lib/types.ts`: TypeScript mirrors of `backend/app/schemas/pr_schema.py`; keep them in sync.

See the root [README](../README.md) and [CLAUDE.md](../CLAUDE.md).

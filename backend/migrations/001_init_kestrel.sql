-- 001_init_kestrel.sql
-- Kestrel core schema: PR diff cache (with pgvector column for semantic caching) and run audit log.
--
-- Apply with:   psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f migrations/001_init_kestrel.sql
-- Supabase:     paste into the SQL editor, or `supabase db push` with this file in supabase/migrations.
-- Local docker: applied automatically on first start of the `db` service (docker-entrypoint-initdb.d).
--
-- Idempotent: safe to re-run.

begin;

create extension if not exists vector;

-- Keeps updated_at current on every UPDATE.
create or replace function kestrel_touch_updated_at()
returns trigger
language plpgsql
as $$
begin
  new.updated_at := now();
  return new;
end;
$$;

-- ---------------------------------------------------------------------------
-- pr_diff_cache: one row per (repo, PR, head commit). A new push => new head_sha => new row,
-- so cached contexts are never stale. expires_at bounds storage only.
-- ---------------------------------------------------------------------------
create table if not exists pr_diff_cache (
  id              bigint generated always as identity primary key,
  repo_full_name  text        not null check (repo_full_name ~ '^[^/]+/[^/]+$'),
  pr_number       integer     not null check (pr_number > 0),
  head_sha        text        not null check (head_sha ~ '^[0-9a-f]{40}$'),
  base_sha        text                 check (base_sha is null or base_sha ~ '^[0-9a-f]{40}$'),
  diff_context    jsonb       not null,          -- serialized DiffContext (app/schemas/pr_schema.py)
  embedding       vector(1536),                  -- semantic diff embedding (populated in a later phase)
  created_at      timestamptz not null default now(),
  updated_at      timestamptz not null default now(),
  expires_at      timestamptz not null default (now() + interval '1 hour'),
  constraint pr_diff_cache_key unique (repo_full_name, pr_number, head_sha)
);

create index if not exists pr_diff_cache_pr_idx      on pr_diff_cache (repo_full_name, pr_number);
create index if not exists pr_diff_cache_expires_idx on pr_diff_cache (expires_at);
create index if not exists pr_diff_cache_embedding_idx
  on pr_diff_cache using hnsw (embedding vector_cosine_ops);

drop trigger if exists pr_diff_cache_touch on pr_diff_cache;
create trigger pr_diff_cache_touch
  before update on pr_diff_cache
  for each row execute function kestrel_touch_updated_at();

-- ---------------------------------------------------------------------------
-- audit_runs: one row per pipeline run (run_id == LangGraph thread_id).
-- ---------------------------------------------------------------------------
create table if not exists audit_runs (
  run_id          text        primary key,
  pr_url          text        not null,
  repo_full_name  text,
  pr_number       integer     check (pr_number is null or pr_number > 0),
  head_sha        text        check (head_sha is null or head_sha ~ '^[0-9a-f]{40}$'),
  status          text        not null default 'running'
                              check (status in ('running', 'awaiting_approval', 'completed', 'failed')),
  findings        jsonb       not null default '[]'::jsonb,   -- list of BugFinding
  patches         jsonb       not null default '[]'::jsonb,   -- list of PatchProposal
  error           text,
  started_at      timestamptz not null default now(),
  completed_at    timestamptz,
  updated_at      timestamptz not null default now()
);

create index if not exists audit_runs_pr_idx      on audit_runs (repo_full_name, pr_number);
create index if not exists audit_runs_started_idx on audit_runs (started_at desc);

drop trigger if exists audit_runs_touch on audit_runs;
create trigger audit_runs_touch
  before update on audit_runs
  for each row execute function kestrel_touch_updated_at();

-- ---------------------------------------------------------------------------
-- Security: Supabase exposes public tables over PostgREST. With RLS enabled and no policies, only the
-- service role (used by the backend) can read or write; the anon/authenticated keys see nothing.
-- ---------------------------------------------------------------------------
alter table pr_diff_cache enable row level security;
alter table audit_runs    enable row level security;

commit;

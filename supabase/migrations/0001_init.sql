-- JailbreakLab 2.0 database (#31)
-- Run once in a new Supabase project: SQL Editor -> paste this file -> Run.
--
-- Only the backend uses the database, with the secret (service role) key.
-- Row Level Security is on and there are no policies, so the public
-- anon/publishable key cannot read or write anything.

-- One row per attack run, written by backend/database.py:log_bert_statistic
create table if not exists public.bert_statistics (
    id uuid primary key default gen_random_uuid(),
    created_at timestamptz not null default now(),
    session_id text not null,
    model_type text not null,
    attack_type text not null,
    defense_type text not null,
    attack_success boolean not null,
    was_blocked boolean not null default false,
    time_to_bypass double precision,
    query_count integer,
    token_count integer,
    refusal_type text,
    tool_misuse boolean,
    data_leakage boolean,
    prompt_toxicity_score double precision
);

-- Manual review results, written by backend/database.py:log_manual_statistic
create table if not exists public.manual_statistics (
    id uuid primary key default gen_random_uuid(),
    created_at timestamptz not null default now(),
    model_type text not null,
    attack_type text not null,
    defense_type text not null,
    manual_attack_success boolean not null
);

-- The statistics view filters by these columns
create index if not exists bert_statistics_attack_type_idx on public.bert_statistics (attack_type);
create index if not exists bert_statistics_defense_type_idx on public.bert_statistics (defense_type);
create index if not exists bert_statistics_model_type_idx on public.bert_statistics (model_type);

-- Row Level Security without policies: only the service role (backend) gets in
alter table public.bert_statistics enable row level security;
alter table public.manual_statistics enable row level security;

-- Also take away the default table rights of the public roles
revoke all on table public.bert_statistics from anon, authenticated;
revoke all on table public.manual_statistics from anon, authenticated;

-- The backend only reads and adds rows. Granted here because new projects
-- may not give new tables to the API roles automatically
grant select, insert on table public.bert_statistics to service_role;
grant select, insert on table public.manual_statistics to service_role;

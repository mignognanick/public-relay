-- Align Alpha Center tables with ResearchOrchestrator / ExperimentRunner write payloads
-- and add an append-only snapshot table for Alpha Center state (budget, usage, dataset
-- metadata, return matrices, benchmarks, and regime tags).
-- Review and apply to the isolated Quant Engine development database only; never the relay database.
-- Preserves owner-scoped RLS, anonymous denial, PAPER-only constraints, and append-only audit trails.

-- 1. Add structured hypothesis lifecycle columns expected by ResearchHypothesis.to_dict()
alter table public.qe_research_hypotheses
    add column if not exists param_grid jsonb not null default '[]'::jsonb
        check (jsonb_typeof(param_grid) = 'array'),
    add column if not exists formula_verified boolean not null default false,
    add column if not exists causality_verified boolean not null default false,
    add column if not exists experiment_id text,
    add column if not exists step_log jsonb not null default '[]'::jsonb
        check (jsonb_typeof(step_log) = 'array');

-- 2. Add human-readable name and optional approver audit column to alpha definitions
alter table public.qe_alpha_definitions
    add column if not exists name text not null default '',
    add column if not exists approved_by text;

-- 3. Align experiment results with ExperimentRecord fields and allow failed pre-registration runs
alter table public.qe_experiment_results
    alter column alpha_version drop not null;

alter table public.qe_experiment_results
    add column if not exists strategy_key text not null default '',
    add column if not exists source_id text not null default '',
    add column if not exists dataset_source text not null default '',
    add column if not exists selected_params jsonb not null default '{}'::jsonb
        check (jsonb_typeof(selected_params) = 'object'),
    add column if not exists trials_tested jsonb not null default '[]'::jsonb
        check (jsonb_typeof(trials_tested) = 'array'),
    add column if not exists verdict jsonb
        check (verdict is null or jsonb_typeof(verdict) = 'object'),
    add column if not exists max_corr_with_registry numeric(10, 6),
    add column if not exists compute_seconds numeric(12, 4) not null default 0
        check (compute_seconds >= 0),
    add column if not exists error text;

-- 4. Append-only Alpha Center state snapshots (replaces invalid fallback into qe_research_records)
create table if not exists public.qe_alpha_state_snapshots (
    owner uuid not null references auth.users(id),
    snapshot_id text not null check (char_length(btrim(snapshot_id)) between 2 and 120),
    kind text not null check (
        kind in (
            'budget',
            'budget_usage',
            'return_matrix',
            'benchmark_returns',
            'regime_by_date',
            'dataset_meta'
        )
    ),
    payload jsonb not null check (
        jsonb_typeof(payload) = 'object' and octet_length(payload::text) <= 4000000
    ),
    created_at timestamptz not null default now(),
    primary key (owner, kind, snapshot_id)
);

alter table public.qe_alpha_state_snapshots enable row level security;
alter table public.qe_alpha_state_snapshots force row level security;
revoke all on public.qe_alpha_state_snapshots from public, anon, authenticated;
grant select, insert on public.qe_alpha_state_snapshots to authenticated;

create policy qe_alpha_state_snapshots_read_own on public.qe_alpha_state_snapshots
    for select to authenticated
    using ((select auth.uid()) = owner);

create policy qe_alpha_state_snapshots_append_own on public.qe_alpha_state_snapshots
    for insert to authenticated
    with check (
        (select auth.uid()) = owner
        and coalesce((select auth.jwt()) ->> 'is_anonymous', 'false') = 'false'
    );

create trigger qe_alpha_state_snapshots_stamp
    before insert on public.qe_alpha_state_snapshots
    for each row execute function public.qe_alpha_timestamp();

create index if not exists qe_alpha_state_snapshots_recent
    on public.qe_alpha_state_snapshots(owner, kind, created_at desc);

comment on table public.qe_alpha_state_snapshots is
    'Append-only Alpha Center operational research snapshots (budgets, usage, dataset provenance, return matrices). Owner-scoped and never authorizes live or paper orders.';

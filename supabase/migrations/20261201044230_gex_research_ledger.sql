-- Proposed development migration. Existing immutable owner RLS and grants are retained.
alter table public.qe_terminal_records drop constraint qe_terminal_records_kind_check;
alter table public.qe_terminal_records add constraint qe_terminal_records_kind_check check
 (kind in ('recommendation','decision','receipt','visualization','heartbeat','shadow_claim','shadow_run',
 'research_job','research_job_claim','research_job_plan','research_job_result',
 'gex_settings','gex_claim','gex_snapshot','gex_comparison','gex_inputs','gex_comparison_part'));
-- Restrict anonymous reads of the new records without changing existing terminal policies.
create policy qe_gex_registered_read on public.qe_terminal_records as restrictive
 for select to authenticated using (
 kind not in ('gex_settings','gex_claim','gex_snapshot','gex_comparison','gex_inputs','gex_comparison_part')
 or coalesce((select auth.jwt())->>'is_anonymous','false')='false');

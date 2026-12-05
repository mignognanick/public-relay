-- Development control plane only. Does not change production relay tables/functions.
alter table public.qe_terminal_records drop constraint qe_terminal_records_kind_check;
alter table public.qe_terminal_records add constraint qe_terminal_records_kind_check check
 (kind in ('recommendation','decision','receipt','visualization','heartbeat','shadow_claim','shadow_run',
 'research_job','research_job_claim','research_job_plan','research_job_result',
 'core_config','core_event','core_regime','core_signal','core_claim','core_result','core_worker','core_binding','core_error'));
create policy qe_core_registered_read on public.qe_terminal_records as restrictive
 for select to authenticated using (
 kind not like 'core\_%' escape '\' or coalesce((select auth.jwt())->>'is_anonymous','false')='false');
create function public.qe_core_pending() returns setof public.qe_terminal_records
language sql stable security invoker set search_path='' as $$
 select s.* from public.qe_terminal_records s
 where s.owner=(select auth.uid()) and s.kind='core_signal'
 and coalesce((select auth.jwt())->>'is_anonymous','false')='false'
 and not exists (select 1 from public.qe_terminal_records r
   where r.owner=s.owner and r.kind='core_result' and r.id=s.id)
 order by case s.payload->'event'->>'intent' when 'exit' then 0 else 1 end,s.created_at,s.id limit 100;
$$;
revoke all on function public.qe_core_pending() from public,anon;
grant execute on function public.qe_core_pending() to authenticated;

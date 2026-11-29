-- Development-only research queue. Existing immutable owner RLS is retained.
alter table public.qe_terminal_records drop constraint qe_terminal_records_kind_check;
alter table public.qe_terminal_records add constraint qe_terminal_records_kind_check check
 (kind in ('recommendation','decision','receipt','visualization','heartbeat','shadow_claim','shadow_run',
 'research_job','research_job_claim','research_job_plan','research_job_result'));

create function public.qe_research_pending() returns setof public.qe_terminal_records
language sql stable security invoker set search_path='' as $$
 select j.* from public.qe_terminal_records j
 where j.owner=(select auth.uid()) and j.kind='research_job'
 and coalesce((select auth.jwt())->>'is_anonymous','false')='false'
 and not exists (select 1 from public.qe_terminal_records r
   where r.owner=j.owner and r.kind='research_job_result' and r.id=j.id)
 order by j.created_at,j.id limit 50;
$$;
revoke all on function public.qe_research_pending() from public,anon;
grant execute on function public.qe_research_pending() to authenticated;

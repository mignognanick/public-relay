-- Development dashboard only. Recommendations are not execution authorization.
create table public.qe_terminal_records (
 owner uuid not null references auth.users(id),
 kind text not null check (kind in ('recommendation','decision','receipt','visualization','heartbeat')),
 id text not null check (char_length(id) between 1 and 160),
 parent text not null default '',
 payload jsonb not null check (jsonb_typeof(payload)='object' and octet_length(payload::text)<=200000),
 created_at timestamptz not null default clock_timestamp(),
 primary key(owner,kind,id)
);
alter table public.qe_terminal_records enable row level security;
alter table public.qe_terminal_records force row level security;
revoke all on public.qe_terminal_records from public,anon,authenticated;
grant select,insert on public.qe_terminal_records to authenticated;
create policy qe_terminal_read on public.qe_terminal_records for select to authenticated using ((select auth.uid())=owner);
create policy qe_terminal_append on public.qe_terminal_records for insert to authenticated
 with check ((select auth.uid())=owner and coalesce((select auth.jwt())->>'is_anonymous','false')='false');
create index qe_terminal_parent on public.qe_terminal_records(owner,kind,parent,created_at desc);
create trigger qe_terminal_stamp before insert on public.qe_terminal_records
 for each row execute function public.qe_research_timestamp();

create function public.qe_terminal_commit(p_expected bigint, p_state jsonb, p_reason text, p_records jsonb)
 returns jsonb language plpgsql security invoker set search_path='' as $$
declare actor uuid := auth.uid(); current_version bigint; item jsonb;
begin
 if actor is null or coalesce(auth.jwt()->>'is_anonymous','false') <> 'false' then
  raise exception 'Registered owner required' using errcode='42501';
 end if;
 if jsonb_typeof(p_records)<>'array' or jsonb_array_length(p_records) not between 1 and 10 then
  raise exception 'Invalid record batch' using errcode='22023';
 end if;
 perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(actor::text,0));
 select coalesce(max(version),0) into current_version from public.qe_versions where owner=actor;
 if p_expected is not null and p_expected<>current_version then
  raise exception 'Configuration version conflict' using errcode='23505';
 end if;
 if p_state is not null then
  if p_expected is null then raise exception 'Expected version required' using errcode='22023'; end if;
  insert into public.qe_versions(owner,version,state,reason) values(actor,current_version+1,p_state,p_reason);
  current_version:=current_version+1;
 end if;
 for item in select value from jsonb_array_elements(p_records) loop
  insert into public.qe_terminal_records(owner,kind,id,parent,payload)
   values(actor,item->>'kind',item->>'id',coalesce(item->>'parent',''),item->'payload');
 end loop;
 return jsonb_build_object('configuration_version',current_version);
end;
$$;
revoke all on function public.qe_terminal_commit(bigint,jsonb,text,jsonb) from public,anon;
grant execute on function public.qe_terminal_commit(bigint,jsonb,text,jsonb) to authenticated;

-- Serialize all dashboard config writers with non-mutating recommendation approvals.
create or replace function public.qe_check_version() returns trigger
language plpgsql security invoker set search_path='' as $$
declare previous bigint;
begin
 if new.owner is distinct from auth.uid() then
  raise exception 'Owner mismatch' using errcode='42501';
 end if;
 perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(new.owner::text,0));
 select coalesce(max(version),0) into previous from public.qe_versions where owner=new.owner;
 if new.version<>previous+1 then
  raise exception 'Configuration version conflict' using errcode='23505';
 end if;
 new.created_at:=clock_timestamp();
 return new;
end;
$$;

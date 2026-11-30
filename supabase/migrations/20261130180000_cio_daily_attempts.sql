-- Development dashboard only. Tracks per-owner daily AI CIO attempt reservations
-- so failed or timed-out OpenAI calls do not consume the daily allowance while
-- concurrent requests remain bounded by QE_CIO_DAILY_LIMIT.
-- Apply only to the isolated Quant Engine development database after
-- 20261128051647_recommendation_terminal.sql (never the production relay database).

create table public.qe_cio_attempts (
    owner uuid not null references auth.users(id),
    attempt_id text not null check (char_length(attempt_id) between 1 and 160),
    utc_day text not null check (utc_day ~ '^\d{4}-\d{2}-\d{2}$'),
    source text not null check (source in ('shadow', 'research')),
    ref_id text not null check (char_length(ref_id) between 1 and 160),
    status text not null check (status in ('pending', 'succeeded', 'failed')),
    created_at timestamptz not null default clock_timestamp(),
    updated_at timestamptz not null default clock_timestamp(),
    primary key (owner, attempt_id)
);

alter table public.qe_cio_attempts enable row level security;
alter table public.qe_cio_attempts force row level security;
revoke all on public.qe_cio_attempts from public, anon, authenticated;
grant select, insert, update on public.qe_cio_attempts to authenticated;

create policy qe_cio_attempts_read on public.qe_cio_attempts
    for select to authenticated
    using ((select auth.uid()) = owner);

create policy qe_cio_attempts_insert on public.qe_cio_attempts
    for insert to authenticated
    with check (
        (select auth.uid()) = owner
        and coalesce((select auth.jwt()) ->> 'is_anonymous', 'false') = 'false'
        and status = 'pending'
    );

create policy qe_cio_attempts_update on public.qe_cio_attempts
    for update to authenticated
    using (
        (select auth.uid()) = owner
        and status = 'pending'
    )
    with check (
        (select auth.uid()) = owner
        and coalesce((select auth.jwt()) ->> 'is_anonymous', 'false') = 'false'
        and status in ('succeeded', 'failed')
    );

create index qe_cio_attempts_owner_day
    on public.qe_cio_attempts(owner, utc_day, status, created_at desc);

create function public.qe_cio_attempts_before_insert() returns trigger
language plpgsql security invoker set search_path = '' as $$
begin
    if new.owner is distinct from auth.uid() then
        raise exception 'Owner mismatch' using errcode = '42501';
    end if;
    new.created_at := clock_timestamp();
    new.updated_at := new.created_at;
    return new;
end;
$$;

create trigger qe_cio_attempts_stamp_insert
    before insert on public.qe_cio_attempts
    for each row execute function public.qe_cio_attempts_before_insert();

create function public.qe_cio_attempts_before_update() returns trigger
language plpgsql security invoker set search_path = '' as $$
begin
    if old.owner is distinct from auth.uid() or new.owner is distinct from old.owner then
        raise exception 'Owner mismatch' using errcode = '42501';
    end if;
    if old.status <> 'pending' then
        raise exception 'Finalized AI attempt cannot be modified' using errcode = '42501';
    end if;
    if new.attempt_id is distinct from old.attempt_id
        or new.utc_day is distinct from old.utc_day
        or new.source is distinct from old.source
        or new.ref_id is distinct from old.ref_id
        or new.created_at is distinct from old.created_at then
        raise exception 'Immutable AI attempt fields cannot be modified' using errcode = '42501';
    end if;
    new.updated_at := clock_timestamp();
    return new;
end;
$$;

create trigger qe_cio_attempts_stamp_update
    before update on public.qe_cio_attempts
    for each row execute function public.qe_cio_attempts_before_update();

create function public.qe_cio_usage(p_limit integer, p_ttl_seconds integer default 120)
returns jsonb language plpgsql security invoker set search_path = '' as $$
declare
    actor uuid := auth.uid();
    v_now timestamptz := clock_timestamp();
    v_day text := pg_catalog.to_char(v_now at time zone 'UTC', 'YYYY-MM-DD');
    v_cutoff timestamptz;
    v_used integer;
    v_pending integer;
begin
    if actor is null or coalesce(auth.jwt() ->> 'is_anonymous', 'false') <> 'false' then
        raise exception 'Registered owner required' using errcode = '42501';
    end if;
    if p_limit is null or p_limit < 1 then
        raise exception 'Invalid daily limit' using errcode = '22023';
    end if;
    if p_ttl_seconds is null or p_ttl_seconds not between 1 and 3600 then
        raise exception 'Invalid TTL' using errcode = '22023';
    end if;
    v_cutoff := v_now - pg_catalog.make_interval(secs => p_ttl_seconds);
    select
        coalesce(sum(case when status = 'succeeded' then 1 else 0 end), 0)::integer,
        coalesce(sum(case when status = 'pending' and created_at > v_cutoff then 1 else 0 end), 0)::integer
    into v_used, v_pending
    from public.qe_cio_attempts
    where owner = actor and utc_day = v_day;
    return jsonb_build_object(
        'utc_day', v_day,
        'limit', p_limit,
        'used', v_used,
        'pending', v_pending,
        'remaining', greatest(0, p_limit - v_used - v_pending)
    );
end;
$$;
revoke all on function public.qe_cio_usage(integer, integer) from public, anon;
grant execute on function public.qe_cio_usage(integer, integer) to authenticated;

create function public.qe_cio_reserve(
    p_attempt_id text,
    p_source text,
    p_ref_id text,
    p_limit integer,
    p_ttl_seconds integer default 120
)
returns jsonb language plpgsql security invoker set search_path = '' as $$
declare
    actor uuid := auth.uid();
    v_now timestamptz;
    v_day text;
    v_cutoff timestamptz;
    v_used integer;
    v_pending integer;
begin
    if actor is null or coalesce(auth.jwt() ->> 'is_anonymous', 'false') <> 'false' then
        raise exception 'Registered owner required' using errcode = '42501';
    end if;
    if p_limit is null or p_limit < 1 then
        raise exception 'Invalid daily limit' using errcode = '22023';
    end if;
    if p_ttl_seconds is null or p_ttl_seconds not between 1 and 3600 then
        raise exception 'Invalid TTL' using errcode = '22023';
    end if;
    perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended('qe_cio_attempts:' || actor::text, 0));
    v_now := clock_timestamp();
    v_day := pg_catalog.to_char(v_now at time zone 'UTC', 'YYYY-MM-DD');
    v_cutoff := v_now - pg_catalog.make_interval(secs => p_ttl_seconds);
    select
        coalesce(sum(case when status = 'succeeded' then 1 else 0 end), 0)::integer,
        coalesce(sum(case when status = 'pending' and created_at > v_cutoff then 1 else 0 end), 0)::integer
    into v_used, v_pending
    from public.qe_cio_attempts
    where owner = actor and utc_day = v_day;
    if v_used + v_pending >= p_limit then
        return jsonb_build_object(
            'allowed', false,
            'attempt_id', null,
            'utc_day', v_day,
            'limit', p_limit,
            'used', v_used,
            'pending', v_pending,
            'remaining', 0
        );
    end if;
    insert into public.qe_cio_attempts(owner, attempt_id, utc_day, source, ref_id, status)
    values (actor, p_attempt_id, v_day, p_source, p_ref_id, 'pending');
    return jsonb_build_object(
        'allowed', true,
        'attempt_id', p_attempt_id,
        'utc_day', v_day,
        'limit', p_limit,
        'used', v_used,
        'pending', v_pending + 1,
        'remaining', greatest(0, p_limit - v_used - v_pending - 1)
    );
end;
$$;
revoke all on function public.qe_cio_reserve(text, text, text, integer, integer) from public, anon;
grant execute on function public.qe_cio_reserve(text, text, text, integer, integer) to authenticated;

create function public.qe_cio_complete(p_attempt_id text, p_status text)
returns jsonb language plpgsql security invoker set search_path = '' as $$
declare
    actor uuid := auth.uid();
    v_updated integer;
begin
    if actor is null or coalesce(auth.jwt() ->> 'is_anonymous', 'false') <> 'false' then
        raise exception 'Registered owner required' using errcode = '42501';
    end if;
    if p_status not in ('succeeded', 'failed') then
        raise exception 'Invalid completion status' using errcode = '22023';
    end if;
    perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended('qe_cio_attempts:' || actor::text, 0));
    update public.qe_cio_attempts
    set status = p_status
    where owner = actor and attempt_id = p_attempt_id and status = 'pending';
    get diagnostics v_updated = row_count;
    return jsonb_build_object(
        'attempt_id', p_attempt_id,
        'status', p_status,
        'updated', v_updated > 0
    );
end;
$$;
revoke all on function public.qe_cio_complete(text, text) from public, anon;
grant execute on function public.qe_cio_complete(text, text) to authenticated;

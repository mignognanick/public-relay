-- Order-free shadow evidence; same immutable owner RLS and atomic commit RPC.
-- Apply only to a development database after recommendation_terminal.
alter table public.qe_terminal_records drop constraint qe_terminal_records_kind_check;
alter table public.qe_terminal_records add constraint qe_terminal_records_kind_check
 check (kind in ('recommendation','decision','receipt','visualization','heartbeat','shadow_claim','shadow_run'));

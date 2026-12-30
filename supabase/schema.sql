create table if not exists rooms (
  code text primary key,
  state jsonb not null,
  updated_at timestamptz not null default now()
);
-- Only the server (secret key) touches this table; browsers never talk to Supabase directly.
alter table rooms enable row level security;
-- New projects may not open new tables to the server by themselves.
grant usage on schema public to service_role;
grant select, insert, update, delete on table rooms to service_role;
